"""真 Redis 集成测试：只有配了 `REDIS_URL` 才跑。

为什么单独一个文件：假账本（`tests/test_limit_redis.py`）验证的是**我们的意图**
——「两个副本合计计数」「凭据退回原格」这些语义，在假账本里是按设计实现的，
所以它证明不了「Lua 脚本在真的 Redis 上算出来也是这个数」。

而这一层恰恰是最容易出错的地方：Lua 里的 `HGETALL` 遍历、`string.match`
取秒数、`tonumber` 转换，任何一处写错，假账本都会照单全收地「通过」。
本机以前连不上 docker，于是共享账本的真身从未被验证过——现在能连上了，
就该把它验一遍。

需要真 Redis 的原因只有一个：判定必须原子（两个副本不能同时看到「还差一点」）。
这个性质只能靠真 Redis 的单线程执行 Lua 来保证，假客户端验不了。

为什么要显式开关（`AI_FDE_RUN_DB_INTEGRATION=1`）与专用变量名
（`AI_FDE_TEST_REDIS_URL`）：`build_server()` 是「地址即开关」，REDIS_URL 非空就装真
共享账本。开发机上 export 过一次之后，**单元测试**就会静默连到真 Redis（假账本
的单测随即失效或直接报错）。conftest 因此把部署用的 REDIS_URL 搬到这个专用变量
名、再从环境里删掉；这里则相反：显式开启才读。

    AI_FDE_RUN_DB_INTEGRATION=1 AI_FDE_TEST_REDIS_URL='redis://127.0.0.1:6379/0' \
        .venv/Scripts/python.exe -m pytest tests/test_limit_redis_integration.py -q
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid

import pytest

from gateway.limit import Limits
from gateway.limit.limiter import LimitDecision
from gateway.limit.redis_limiter import (
    CHARGE_SEPARATOR,
    RedisBucketLimiter,
    RedisBucketStore,
    build_redis_limiter,
)

_ENABLED = os.environ.get("AI_FDE_RUN_DB_INTEGRATION") == "1"
REDIS_URL = (
    os.environ.get("AI_FDE_TEST_REDIS_URL")
    or os.environ.get("REDIS_URL")
    or ""
).strip()
pytestmark = pytest.mark.skipif(
    not (_ENABLED and REDIS_URL),
    reason="未显式开启真库集成测试（AI_FDE_RUN_DB_INTEGRATION=1）或未配置 AI_FDE_TEST_REDIS_URL",
)


def _key(prefix: str) -> str:
    """每次用独立的主体，避免与其它测试互相干扰（同一库、同一槽）。"""
    return f"rl:{{{prefix}:{uuid.uuid4().hex[:10]}}}"


@pytest.fixture
async def limiter():
    """建真客户端；测完把本次用过的键删掉，别在库里留垃圾。"""
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.from_url(
        REDIS_URL, decode_responses=True, socket_timeout=5.0, socket_connect_timeout=5.0
    )
    store = RedisBucketStore(client)
    used: list[str] = []
    try:
        yield store, used
    finally:
        for key in used:
            try:
                await client.delete(key)
            except Exception:  # noqa: BLE001 - 清理失败不该让测试红
                pass
        await client.aclose()


async def _admit(store, key, *, req_limit=10, token_limit=1000, tokens=0, now=None):
    moment = time.time() if now is None else now
    return await store.admit(
        key, req_limit=req_limit, token_limit=token_limit, tokens=tokens, now=moment
    )


@pytest.mark.asyncio
async def test_two_clients_share_one_bucket(limiter):
    """两个客户端（模拟两个副本）算的是同一本账。"""
    store, used = limiter
    key = _key("chat:alice")
    used.append(key)

    first = await _admit(store, key, req_limit=10, token_limit=0)
    second = await _admit(store, key, req_limit=10, token_limit=0)

    assert first["allowed"] and second["allowed"]
    # 第二个客户端看到的剩余，必须已经把第一个客户端用掉的那次算进去
    assert first["req_remaining"] == 9
    assert second["req_remaining"] == 8


@pytest.mark.asyncio
async def test_quota_exhausted_blocks_every_client(limiter):
    """额度用尽后，任何副本都拒绝。"""
    store, used = limiter
    key = _key("chat:bob")
    used.append(key)

    for _ in range(3):
        result = await _admit(store, key, req_limit=3, token_limit=0)
        assert result["allowed"], result

    denied = await _admit(store, key, req_limit=3, token_limit=0)
    assert denied["allowed"] is False
    assert denied["kind"] == "requests"
    assert denied["req_remaining"] == 0
    assert denied["retry_after"] >= 1


@pytest.mark.asyncio
async def test_rejected_request_is_not_recorded(limiter):
    """被拒的请求不记账：否则一次刷超就能把窗口一直占着。"""
    store, used = limiter
    key = _key("chat:carol")
    used.append(key)

    await _admit(store, key, req_limit=1, token_limit=0)
    denied = await _admit(store, key, req_limit=1, token_limit=0)
    assert denied["allowed"] is False
    assert denied["charge_id"] == "", "被拒的请求不该发出凭据号"

    peek = await store.peek(key, req_limit=1, token_limit=0, now=time.time())
    assert peek["req_remaining"] == 0, "被拒的那次不能计入"


@pytest.mark.asyncio
async def test_refund_returns_tokens_to_original_bucket(limiter):
    """退补必须回到原来那一格——这是凭据号存在的全部理由。"""
    store, used = limiter
    key = _key("chat:dave")
    used.append(key)

    admitted = await _admit(store, key, req_limit=10, token_limit=1000, tokens=100)
    assert admitted["allowed"]
    charge_id = admitted["charge_id"]
    assert charge_id.startswith(key + CHARGE_SEPARATOR)

    before = await store.peek(key, req_limit=10, token_limit=1000, now=time.time())
    assert before["token_remaining"] == 900

    given = await store.refund(charge_id, 100)
    assert given == 100

    after = await store.peek(key, req_limit=10, token_limit=1000, now=time.time())
    assert after["token_remaining"] == 1000, "退补后用量额度应回到预扣前"


@pytest.mark.asyncio
async def test_double_refund_is_noop(limiter):
    """同一凭据退两次，第二次是空操作——否则额度会被退成负数（多退=多给）。"""
    store, used = limiter
    key = _key("chat:erin")
    used.append(key)

    admitted = await _admit(store, key, req_limit=10, token_limit=1000, tokens=50)
    charge_id = admitted["charge_id"]

    assert await store.refund(charge_id, 50) == 50
    assert await store.refund(charge_id, 50) == 0, "凭据已删除，第二次退补必须空操作"

    after = await store.peek(key, req_limit=10, token_limit=1000, now=time.time())
    assert after["token_remaining"] == 1000


@pytest.mark.asyncio
async def test_refund_cannot_exceed_charged_amount(limiter):
    """退补额不能超过预扣额：调用方算错了也不能把额度退成负数。"""
    store, used = limiter
    key = _key("chat:frank")
    used.append(key)

    admitted = await _admit(store, key, req_limit=10, token_limit=1000, tokens=30)
    given = await store.refund(admitted["charge_id"], 999)
    assert given == 30, "只能退到预扣额为止"

    after = await store.peek(key, req_limit=10, token_limit=1000, now=time.time())
    assert after["token_remaining"] == 1000


@pytest.mark.asyncio
async def test_old_buckets_fall_out_of_window(limiter):
    """窗口是滑动的：60 秒前的分桶不再计入。"""
    store, used = limiter
    key = _key("chat:grace")
    used.append(key)

    now = time.time()
    await _admit(store, key, req_limit=10, token_limit=0, now=now - 120)
    assert (await store.peek(key, req_limit=10, token_limit=0, now=now))["req_remaining"] == 10

    await _admit(store, key, req_limit=10, token_limit=0, now=now)
    assert (await store.peek(key, req_limit=10, token_limit=0, now=now))["req_remaining"] == 9


@pytest.mark.asyncio
async def test_keys_share_one_hash_slot(limiter):
    """分桶键与凭据键必须落在同一个槽，否则 Cluster 下 Lua 读不到第二个键。"""
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.from_url(REDIS_URL, decode_responses=True)
    try:
        key = _key("chat:heidi")
        admitted = await _admit(RedisBucketStore(client), key, req_limit=5, token_limit=0)
        suffix = admitted["charge_id"].rsplit(CHARGE_SEPARATOR, 1)[-1]
        charge_key = f"{key}:charge:{suffix}"
        slot_main = await client.cluster("keyslot", key)
        slot_charge = await client.cluster("keyslot", charge_key)
        assert slot_main == slot_charge, "分桶键与凭据键不在同一槽"
    except Exception as exc:  # noqa: BLE001 - 单机 Redis 没有 cluster 子命令
        if "cluster" not in str(exc).lower() and "unknown" not in str(exc).lower():
            raise
        # 单机模式：至少确认两个键都真的存在
        assert await client.exists(key) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_limiter_maps_snapshot_and_refunds(limiter):
    """限流器这一层：判定、快照、退补三件事在真 Redis 上连成一条。"""
    store, used = limiter
    key = _key("chat:ivan")
    used.append(key)
    lim = RedisBucketLimiter(store)

    decision = await lim.admit(key, req_limit=4, token_limit=100, tokens=10)
    assert decision.allowed
    assert decision.snapshot is not None
    assert decision.snapshot.req_limit == 4
    assert decision.snapshot.token_remaining == 90
    assert decision.charge_id

    await lim.refund(decision.charge_id, 10)
    peeked = await lim.peek(key, req_limit=4, token_limit=100)
    assert peeked.token_remaining == 100


@pytest.mark.asyncio
async def test_redis_failure_falls_open():
    """账本连不上时放行并告警——限流是保护层，不能把业务打死。"""
    from gateway.limit import enforce

    class Broken:
        async def admit(self, *args, **kwargs):
            from gateway.audit.queue import QueueUnavailable

            raise QueueUnavailable("redis 连不上")

    decision = await enforce(Broken(), Limits({"chat": (60, 20000)}), "chat", "k")
    assert decision.allowed is True
    assert decision.snapshot is not None
    assert decision.snapshot.req_limit == 60


@pytest.mark.asyncio
async def test_build_redis_limiter_against_real_redis():
    """按地址建的限流器在真 Redis 上能跑通一次完整判定。"""
    lim = build_redis_limiter(REDIS_URL)
    key = _key("chat:judy")
    decision = await lim.admit(key, req_limit=2, token_limit=0)
    assert decision.allowed
    assert decision.snapshot is not None
    assert decision.snapshot.req_remaining == 1

    import redis.asyncio as redis_asyncio

    client = redis_asyncio.from_url(REDIS_URL, decode_responses=True)
    try:
        await client.delete(key)
    finally:
        await client.aclose()
