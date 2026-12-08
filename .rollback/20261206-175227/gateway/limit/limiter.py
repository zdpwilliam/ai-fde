"""额度记账：60 秒滑动窗口内的调用次数与用量。

本模块不依赖 HTTP、不依赖 FastAPI，可纯单测。
阈值语义：``0`` 表示该维度不检查（不是「拒绝全部」）。
"""
from __future__ import annotations

import math
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Callable, Deque, Dict, Optional, Protocol, Tuple

DEFAULT_WINDOW_SECONDS = 60.0
CHARGE_SEPARATOR = "#"


def _new_charge_id(key: str) -> str:
    return f"{key}{CHARGE_SEPARATOR}{uuid.uuid4().hex[:8]}"


def _split_charge_id(charge_id: str) -> str:
    """凭据号拆回计量键；没有分隔符时按计量键本身处理（旧调用与手写测试）。"""
    key, sep, _suffix = charge_id.rpartition(CHARGE_SEPARATOR)
    return key if sep else charge_id
UNLIMITED = 0

KIND_REQUESTS = "requests"
KIND_TOKENS = "tokens"


@dataclass(slots=True)
class LimitSnapshot:
    """六个额度头的取值，全部为整数。"""

    req_limit: int
    req_remaining: int
    req_reset: int
    token_limit: int
    token_remaining: int
    token_reset: int


@dataclass(slots=True)
class LimitDecision:
    allowed: bool
    kind: str = ""
    retry_after: int = 0
    snapshot: Optional[LimitSnapshot] = None
    # 退补凭据：通过时非空，拒绝时为空（拒绝不记账，也就没有要退的东西）。
    charge_id: str = ""


class RateLimiter(Protocol):
    """额度协议：换共享存储时只需实现这套方法。"""

    def admit(
        self, key: str, *, req_limit: int, token_limit: int, tokens: int = 0
    ) -> LimitDecision: ...

    def refund(self, charge_id: str, tokens: int) -> None: ...

    def peek(self, key: str, *, req_limit: int, token_limit: int) -> LimitSnapshot: ...


class SlidingWindowLimiter:
    """进程内实现：每个计量键一条事件队列，事件为 ``(时刻, 用量)``。

    单进程前提：多副本部署时各副本各算各的，额度实际等于「阈值 × 副本数」。
    """

    def __init__(
        self,
        *,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window = float(window_seconds)
        self._clock = clock
        self._buckets: Dict[str, Deque[Tuple[float, int]]] = {}

    # ------------------------------------------------------------------ 内部
    @property
    def window_seconds(self) -> float:
        return self._window

    def _bucket(self, key: str, now: float) -> Deque[Tuple[float, int]]:
        events = self._buckets.get(key)
        if events is None:
            events = deque()
            self._buckets[key] = events
        self._purge(events, now)
        return events

    def _purge(self, events: Deque[Tuple[float, int]], now: float) -> None:
        horizon = now - self._window
        while events and events[0][0] <= horizon:
            events.popleft()

    def _seconds_until(self, moment: float, now: float) -> int:
        return max(1, int(math.ceil(moment + self._window - now)))

    def _reset_of(self, events: Deque[Tuple[float, int]], now: float) -> int:
        if not events:
            return max(1, int(math.ceil(self._window)))
        return self._seconds_until(events[0][0], now)

    def _reset_for_tokens(
        self, events: Deque[Tuple[float, int]], now: float, excess: int
    ) -> int:
        """用量要腾出 ``excess`` 才够用，返回最早能满足的时刻距今秒数。"""
        if not events:
            return max(1, int(math.ceil(self._window)))
        released = 0
        for ts, tokens in events:
            released += tokens
            if released >= excess:
                return self._seconds_until(ts, now)
        return self._seconds_until(events[0][0], now)

    # ------------------------------------------------------------------ 协议
    def admit(
        self, key: str, *, req_limit: int, token_limit: int, tokens: int = 0
    ) -> LimitDecision:
        now = self._clock()
        events = self._bucket(key, now)
        req_used = len(events)
        token_used = sum(item for _, item in events)

        if req_limit != UNLIMITED and req_used + 1 > req_limit:
            return LimitDecision(
                allowed=False,
                kind=KIND_REQUESTS,
                retry_after=self._reset_of(events, now),
                snapshot=self._snapshot(events, now, req_limit, token_limit),
            )
        if token_limit != UNLIMITED and token_used + tokens > token_limit:
            excess = token_used + tokens - token_limit
            return LimitDecision(
                allowed=False,
                kind=KIND_TOKENS,
                retry_after=self._reset_for_tokens(events, now, excess),
                snapshot=self._snapshot(events, now, req_limit, token_limit),
            )

        events.append((now, max(0, int(tokens))))
        return LimitDecision(
            allowed=True,
            snapshot=self._snapshot(events, now, req_limit, token_limit),
            charge_id=_new_charge_id(key),
        )

    def refund(self, charge_id: str, tokens: int) -> None:
        """退回用量；只减用量、不删事件（调用次数已经发生）。

        ``charge_id`` 形如 ``"{key}#{随机后缀}"``：进程内没有第二个副本，
        凭据只需要把键带回来，退补仍从队尾往前扣。
        """
        if tokens <= 0:
            return
        key = _split_charge_id(charge_id)
        if not key:
            return
        now = self._clock()
        events = self._bucket(key, now)
        remaining = int(tokens)
        for index in range(len(events) - 1, -1, -1):
            ts, used = events[index]
            if used <= 0:
                continue
            take = min(used, remaining)
            events[index] = (ts, used - take)
            remaining -= take
            if remaining <= 0:
                return

    def peek(self, key: str, *, req_limit: int, token_limit: int) -> LimitSnapshot:
        now = self._clock()
        events = self._bucket(key, now)
        return self._snapshot(events, now, req_limit, token_limit)

    def _snapshot(
        self,
        events: Deque[Tuple[float, int]],
        now: float,
        req_limit: int,
        token_limit: int,
    ) -> LimitSnapshot:
        req_used = len(events)
        token_used = sum(item for _, item in events)
        req_remaining = 0 if req_limit == UNLIMITED else max(0, req_limit - req_used)
        token_remaining = (
            0 if token_limit == UNLIMITED else max(0, token_limit - token_used)
        )
        return LimitSnapshot(
            req_limit=req_limit,
            req_remaining=req_remaining,
            req_reset=self._reset_of(events, now),
            token_limit=token_limit,
            token_remaining=token_remaining,
            token_reset=self._reset_of(events, now),
        )
