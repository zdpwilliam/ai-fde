"""限流：端点阈值表、计量键拼装、判定助手。

阈值语义：``0`` 表示该维度不检查；非法配置回落到默认值并告警。
判定异常一律 fail-open（放行并告警）：限流是保护层，不是合规层。
"""
from __future__ import annotations

import inspect
import logging
import os
from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Tuple

from gateway.limit.limiter import (
    DEFAULT_WINDOW_SECONDS,
    KIND_REQUESTS,
    KIND_TOKENS,
    UNLIMITED,
    LimitDecision,
    LimitSnapshot,
    RateLimiter,
    SlidingWindowLimiter,
)

from gateway.limit.redis_limiter import (
    BucketStore,
    RedisBucketLimiter,
    RedisBucketStore,
    build_redis_limiter,
)

__all__ = [
    "await_maybe",
    "DEFAULTS",
    "ENDPOINTS",
    "KIND_REQUESTS",
    "KIND_TOKENS",
    "Limits",
    "RateLimiter",
    "BucketStore",
    "RedisBucketLimiter",
    "RedisBucketStore",
    "build_redis_limiter",
    "SlidingWindowLimiter",
    "LimitDecision",
    "LimitSnapshot",
    "enforce",
    "load_limits",
    "refund_amount",
]

log = logging.getLogger("gateway.limit")

ENDPOINTS: Tuple[str, ...] = ("auth", "models", "chat", "audit", "audit_verify", "usage")

#: 每端点（调用次数上限, 用量上限）；0 表示该维度不检查。
DEFAULTS: Dict[str, Tuple[int, int]] = {
    "auth": (10, UNLIMITED),
    "models": (120, UNLIMITED),
    "chat": (60, 20000),
    "audit": (60, UNLIMITED),
    "audit_verify": (20, UNLIMITED),
    # 汇总端点默认 60 次/分、不设 token 额度：只读、按租户聚合，压力远低于推理
    "usage": (60, UNLIMITED),
}

KEY_PREFIX = "RATE_LIMIT_"
SUFFIX_REQUESTS = "_REQ_PER_MIN"
SUFFIX_TOKENS = "_TOKENS_PER_MIN"


@dataclass(slots=True)
class Limits:
    """端点阈值表与实际生效值的查询入口。"""

    table: Dict[str, Tuple[int, int]]

    def of(self, endpoint: str) -> Tuple[int, int]:
        if endpoint in self.table:
            return self.table[endpoint]
        return DEFAULTS.get(endpoint, (UNLIMITED, UNLIMITED))

    def key_for(
        self, endpoint: str, *, sub: Optional[str] = None, host: Optional[str] = None
    ) -> str:
        """有令牌主体时按主体计，否则按来源地址计（登录端点）。"""
        if sub:
            return f"sub:{sub}:{endpoint}"
        return f"ip:{host or 'unknown'}:{endpoint}"


def _read_limit(
    env: Mapping[str, str], key: str, default: int, endpoint: str
) -> int:
    raw = env.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    text = str(raw).strip()
    try:
        value = int(text)
    except ValueError:
        log.warning("限流配置 %s=%r 不是整数，%s 回落到默认值 %d", key, text, endpoint, default)
        return default
    if value < 0:
        log.warning("限流配置 %s=%r 为负数，%s 回落到默认值 %d", key, text, endpoint, default)
        return default
    return value


def load_limits(env: Optional[Mapping[str, str]] = None) -> Limits:
    """从环境解析十个阈值键；缺省用默认表，非法值回落并告警。"""
    source: Mapping[str, str] = os.environ if env is None else env
    table: Dict[str, Tuple[int, int]] = {}
    for endpoint in ENDPOINTS:
        default_requests, default_tokens = DEFAULTS[endpoint]
        name = endpoint.upper()
        requests = _read_limit(
            source, f"{KEY_PREFIX}{name}{SUFFIX_REQUESTS}", default_requests, endpoint
        )
        tokens = _read_limit(
            source, f"{KEY_PREFIX}{name}{SUFFIX_TOKENS}", default_tokens, endpoint
        )
        table[endpoint] = (requests, tokens)
    return Limits(table)


def _fallback_snapshot(req_limit: int, token_limit: int) -> LimitSnapshot:
    window = max(1, int(DEFAULT_WINDOW_SECONDS))
    return LimitSnapshot(
        req_limit=req_limit,
        req_remaining=req_limit,
        req_reset=window,
        token_limit=token_limit,
        token_remaining=token_limit,
        token_reset=window,
    )


async def await_maybe(value):
    """账本可能是进程内的（同步）也可能是共享的（异步），调用方不必分情况。"""
    if inspect.isawaitable(value):
        return await value
    return value


async def enforce(
    limiter: RateLimiter,
    limits: Limits,
    endpoint: str,
    key: str,
    *,
    tokens: int = 0,
) -> LimitDecision:
    """判定并记账；限流器自身异常时放行（fail-open）。"""
    req_limit, token_limit = limits.of(endpoint)
    try:
        return await await_maybe(
            limiter.admit(
                key, req_limit=req_limit, token_limit=token_limit, tokens=tokens
            )
        )
    except Exception:  # noqa: BLE001 - 保护层不允许把缺陷放大成业务故障
        log.warning("限流器判定异常，本次放行（fail-open）", exc_info=True)
        return LimitDecision(
            allowed=True, snapshot=_fallback_snapshot(req_limit, token_limit)
        )


def refund_amount(
    charged: int, *, prompt_tokens: int, used_tokens: int, full: bool
) -> int:
    """算出应退回的用量。

    ``full=True`` 用于输入被拦、上游失败、客户端断开：预扣全部退回。
    其余情形按「预扣 - 输入 - 实际输出」结算，永不为负。
    """
    if full:
        return max(0, int(charged))
    used = max(0, int(prompt_tokens)) + max(0, int(used_tokens))
    return max(0, int(charged) - used)
