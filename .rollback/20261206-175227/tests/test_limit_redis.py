"""共享额度账本：分桶语义、凭据退补、装配降级。

这里用纯 Python 的假账本验「算法」，再用假客户端验「脚本参数与键形」。
真 Redis 只在配了地址时跑（本机没有 Redis 服务，不能把回归卡在外部依赖上）。
"""
from __future__ import annotations

import asyncio
import os
from typing import Any, Dict, List, Optional, Tuple

import pytest

from gateway.limit import DEFAULTS, enforce, Limits
from gateway.limit.limiter import (
    KIND_REQUESTS,
    KIND_TOKENS,
    LimitDecision,
    LimitSnapshot,
    SlidingWindowLimiter,
)
from gateway.limit.redis_limiter import (
    CHARGE_SEPARATOR,
    CHARGE_TTL_SECONDS,
    HASH_TTL_SECONDS,
    RedisBucketLimiter,
    RedisBucketStore,
    _ADMIT_LUA,
    _PEEK_LUA,
    _REFUND_LUA,
    _charge_key,
)


class FakeBucketStore:
    """与 Lua 同语义的内存实现：一秒一格，字段 ``"{sec}:r"`` / ``"{sec}:t"``。"""

    def __init__(self, *, window: int = 60) -> None:
        self.window = window
        self.hashes: Dict[str, Dict[str, int]] = {}
        self.charges: Dict[str, Dict[str, Any]] = {}
        self.fail = False

    async def admit(self, key, *, req_limit, token_limit, tokens, now):
        if self.fail:
            raise RuntimeError("redis down")
        sec = int(now)
        bucket = self.hashes.setdefault(key, {})
        for field in list(bucket):
            if int(field.split(":")[0]) < sec - self.window + 1:
                del bucket[field]
        req_used = sum(v for f, v in bucket.items() if f.endswith(":r"))
        token_used = sum(v for f, v in bucket.items() if f.endswith(":t"))
        if req_limit and req_used + 1 > req_limit:
            return self._payload(False, KIND_REQUESTS, 30, req_limit, req_used, token_limit, token_used)
        if token_limit and token_used + tokens > token_limit:
            return self._payload(False, KIND_TOKENS, 30, req_limit, req_used, token_limit, token_used)
        bucket[f"{sec}:r"] = bucket.get(f"{sec}:r", 0) + 1
        bucket[f"{sec}:t"] = bucket.get(f"{sec}:t", 0) + max(0, tokens)
        suffix = "abcd1234"
        charge_id = f"{key}{CHARGE_SEPARATOR}{suffix}"
        self.charges[charge_id] = {"bucket": key, "field": f"{sec}:t", "tokens": tokens}
        return self._payload(True, "", 0, req_limit, req_used + 1, token_limit, token_used + tokens, charge_id)

    def _payload(self, allowed, kind, retry, req_limit, req_used, token_limit, token_used, charge_id=""):
        return {
            "allowed": allowed,
            "kind": kind,
            "retry_after": retry,
            "req_limit": req_limit,
            "req_remaining": max(0, req_limit - req_used) if req_limit else 0,
            "req_reset": 60,
            "token_limit": token_limit,
            "token_remaining": max(0, token_limit - token_used) if token_limit else 0,
            "token_reset": 60,
            "charge_id": charge_id,
        }

    async def peek(self, key, *, req_limit, token_limit, now):
        bucket = self.hashes.get(key, {})
        req_used = sum(v for f, v in bucket.items() if f.endswith(":r"))
        token_used = sum(v for f, v in bucket.items() if f.endswith(":t"))
        return {
            "req_limit": req_limit,
            "req_remaining": max(0, req_limit - req_used) if req_limit else 0,
            "req_reset": 60,
            "token_limit": token_limit,
            "token_remaining": max(0, token_limit - token_used) if token_limit else 0,
            "token_reset": 60,
        }

    async def refund(self, charge_id, tokens):
        charge = self.charges.pop(charge_id, None)
        if charge is None or tokens <= 0:
            return 0
        give = min(charge["tokens"], tokens)
        bucket = self.hashes.get(charge["bucket"], {})
        if give:
            bucket[charge["field"]] = bucket.get(charge["field"], 0) - give
        return give


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def test_two_replicas_share_one_ledger():
    store = FakeBucketStore()
    clock = Clock()
    a = RedisBucketLimiter(store, clock=clock)
    b = RedisBucketLimiter(store, clock=clock)

    import asyncio

    async def run():
        first = await a.admit("rl:{chat:alice}", req_limit=10, token_limit=100)
        assert first.allowed and first.snapshot.req_remaining == 9
        second = await b.admit("rl:{chat:alice}", req_limit=10, token_limit=100)
        assert second.allowed and second.snapshot.req_remaining == 8

    asyncio.run(run())


def test_reject_does_not_record_and_charge_empty():
    store = FakeBucketStore()

    async def run():
        limiter = RedisBucketLimiter(store)
        first = await limiter.admit("k", req_limit=1, token_limit=100)
        assert first.allowed and first.charge_id
        second = await limiter.admit("k", req_limit=1, token_limit=100)
        assert not second.allowed and second.kind == KIND_REQUESTS
        assert second.charge_id == ""
        # 被拒不记账：剩余仍是 0 而不是负数
        snap = await limiter.peek("k", req_limit=1, token_limit=100)
        assert snap.req_remaining == 0

    asyncio.run(run())


def test_refund_goes_back_to_original_bucket():
    store = FakeBucketStore()

    async def run():
        limiter = RedisBucketLimiter(store)
        d = await limiter.admit("k", req_limit=10, token_limit=1000, tokens=40)
        snap = await limiter.peek("k", req_limit=10, token_limit=1000)
        assert snap.token_remaining == 960
        await limiter.refund(d.charge_id, 40)
        snap = await limiter.peek("k", req_limit=10, token_limit=1000)
        assert snap.token_remaining == 1000

    asyncio.run(run())


def test_double_refund_is_noop():
    store = FakeBucketStore()

    async def run():
        limiter = RedisBucketLimiter(store)
        d = await limiter.admit("k", req_limit=10, token_limit=100, tokens=30)
        await limiter.refund(d.charge_id, 30)
        await limiter.refund(d.charge_id, 30)
        snap = await limiter.peek("k", req_limit=10, token_limit=100)
        assert snap.token_remaining == 100

    asyncio.run(run())


async def test_store_failure_falls_open_through_enforce():
    store = FakeBucketStore()
    store.fail = True
    limiter = RedisBucketLimiter(store)
    decision = await enforce(limiter, Limits(dict(DEFAULTS)), "chat", "k")
    assert decision.allowed
    assert decision.charge_id == ""


class FakeRedis:
    """只记录调用，不解释 Lua。"""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, int, Any]] = []

    async def eval(self, script, numkeys, *args):
        self.calls.append((script, numkeys, args))
        if script is _ADMIT_LUA:
            return [1, "", 0, 10, 9, 60, 100, 90, 60]
        if script is _PEEK_LUA:
            return [10, 9, 60, 100, 90, 60]
        return 5


def test_admit_script_key_shape_and_ttls():
    import asyncio

    redis = FakeRedis()
    store = RedisBucketStore(redis)

    async def run():
        await store.admit("rl:{chat:alice}", req_limit=10, token_limit=100, tokens=7, now=1234.9)

    asyncio.run(run())
    script, numkeys, args = redis.calls[0]
    assert script is _ADMIT_LUA and numkeys == 2
    assert args[0] == "rl:{chat:alice}"
    # 凭据键与分桶键同槽：两个键共用同一个 {tag}
    assert args[1].startswith("rl:{chat:alice}:charge:")
    assert args[1].split("::")[0].split(":charge:")[0] == args[0]
    assert args[2] == 1234  # 秒级取整
    assert args[7] == HASH_TTL_SECONDS and args[8] == CHARGE_TTL_SECONDS


def test_peek_and_refund_scripts_take_expected_keys():
    import asyncio

    redis = FakeRedis()
    store = RedisBucketStore(redis)

    async def run():
        await store.peek("rl:{chat:bob}", req_limit=10, token_limit=100, now=50.2)
        await store.refund("rl:{chat:bob}#deadbeef", 12)

    asyncio.run(run())
    peek_call, refund_call = redis.calls
    assert peek_call[0] is _PEEK_LUA and peek_call[1] == 1
    assert refund_call[0] is _REFUND_LUA and refund_call[1] == 2
    assert refund_call[2][0] == "rl:{chat:bob}:charge:deadbeef"
    assert refund_call[2][1] == "rl:{chat:bob}"
    assert refund_call[2][2] == 12


def test_refund_with_invalid_charge_is_noop():
    import asyncio

    redis = FakeRedis()
    store = RedisBucketStore(redis)
    assert asyncio.run(store.refund("broken", 10)) == 0
    assert redis.calls == []


def test_limiter_maps_snapshot_fields():
    import asyncio

    limiter = RedisBucketLimiter(RedisBucketStore(FakeRedis()))
    snap = asyncio.run(limiter.peek("k", req_limit=10, token_limit=100))
    assert snap == LimitSnapshot(
        req_limit=10, req_remaining=9, req_reset=60,
        token_limit=100, token_remaining=90, token_reset=60,
    )


def test_inprocess_limiter_still_supports_charge_id():
    limiter = SlidingWindowLimiter()
    d = limiter.admit("k", req_limit=10, token_limit=100, tokens=40)
    assert d.charge_id.startswith("k#")
    limiter.refund(d.charge_id, 40)
    snap = limiter.peek("k", req_limit=10, token_limit=100)
    assert snap.token_remaining == 100
    # 没有凭据号时按计量键处理，旧调用不受影响
    limiter.refund("k", 1)
    assert limiter.peek("k", req_limit=10, token_limit=100).token_remaining == 100