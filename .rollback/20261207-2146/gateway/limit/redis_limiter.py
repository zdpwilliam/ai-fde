"""共享额度账本：Redis 每秒分桶 + Lua 原子判定。

为什么不用「每请求一条 ZSET」：60 秒窗口内每个请求一条记录，热点主体会把内存顶起来；
每秒一格则内存只与主体数×端点数×60 有关，与 QPS 无关。

为什么判定与记账必须在一次 Lua 里：两个副本若各自「先算再写」，都会看到「还差一点」而双双通过。
"""
from __future__ import annotations

import time
import uuid
from typing import Any, Dict, Optional, Protocol

from gateway.audit.queue import create_redis_client
from gateway.limit.limiter import (
    KIND_REQUESTS,
    KIND_TOKENS,
    LimitDecision,
    LimitSnapshot,
    UNLIMITED,
)

WINDOW_SECONDS = 60
HASH_TTL_SECONDS = 120
CHARGE_TTL_SECONDS = 120
CHARGE_SEPARATOR = "#"

# KEYS[1] 分桶哈希；KEYS[2] 凭据哈希（同一哈希槽）
# ARGV: now, window, req_limit, token_limit, tokens
_ADMIT_LUA = """
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local req_limit = tonumber(ARGV[3])
local token_limit = tonumber(ARGV[4])
local add_tokens = tonumber(ARGV[5])
local req_used = 0
local token_used = 0
local oldest = nil
local stale = {}
local all = redis.call('HGETALL', KEYS[1])
for i = 1, #all, 2 do
  local field = all[i]
  local value = tonumber(all[i + 1]) or 0
  local sec = tonumber(string.match(field, '^(%d+):'))
  local kind = string.sub(field, -1)
  if sec == nil or sec < now - window + 1 then
    table.insert(stale, field)
  else
    if kind == 'r' then req_used = req_used + value else token_used = token_used + value end
    if oldest == nil or sec < oldest then oldest = sec end
  end
end
if #stale > 0 then redis.call('HDEL', KEYS[1], unpack(stale)) end

local function reset_of(moment)
  local base = moment
  if base == nil then base = now + 1 end
  local reset = base + window - now
  if reset < 1 then reset = 1 end
  return reset
end

local allowed = 1
local kind = ''
local retry = 0
if req_limit ~= 0 and req_used + 1 > req_limit then
  allowed = 0
  kind = 'requests'
  retry = reset_of(oldest)
elseif token_limit ~= 0 and token_used + add_tokens > token_limit then
  allowed = 0
  kind = 'tokens'
  retry = reset_of(oldest)
end

if allowed == 1 then
  local req_field = now .. ':r'
  redis.call('HINCRBY', KEYS[1], req_field, 1)
  req_used = req_used + 1
  local token_field = now .. ':t'
  if add_tokens > 0 then
    redis.call('HINCRBY', KEYS[1], token_field, add_tokens)
    token_used = token_used + add_tokens
  end
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[6]))
  redis.call('HSET', KEYS[2], 'field', token_field, 'tokens', add_tokens)
  redis.call('EXPIRE', KEYS[2], tonumber(ARGV[7]))
end

local req_remaining = req_limit - req_used
if req_limit == 0 then req_remaining = 0 end
if req_remaining < 0 then req_remaining = 0 end
local token_remaining = token_limit - token_used
if token_limit == 0 then token_remaining = 0 end
if token_remaining < 0 then token_remaining = 0 end

return {allowed, kind, retry, req_limit, req_remaining, reset_of(oldest),
        token_limit, token_remaining, reset_of(oldest)}
"""

# KEYS[1] 分桶哈希；ARGV: now, window, req_limit, token_limit
_PEEK_LUA = """
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local req_limit = tonumber(ARGV[3])
local token_limit = tonumber(ARGV[4])
local req_used = 0
local token_used = 0
local oldest = nil
local all = redis.call('HGETALL', KEYS[1])
for i = 1, #all, 2 do
  local sec = tonumber(string.match(all[i], '^(%d+):'))
  local value = tonumber(all[i + 1]) or 0
  if sec ~= nil and sec >= now - window + 1 then
    if string.sub(all[i], -1) == 'r' then req_used = req_used + value else token_used = token_used + value end
    if oldest == nil or sec < oldest then oldest = sec end
  end
end
local function reset_of(moment)
  local base = moment
  if base == nil then base = now + 1 end
  local reset = base + window - now
  if reset < 1 then reset = 1 end
  return reset
end
local req_remaining = req_limit - req_used
if req_limit == 0 then req_remaining = 0 end
if req_remaining < 0 then req_remaining = 0 end
local token_remaining = token_limit - token_used
if token_limit == 0 then token_remaining = 0 end
if token_remaining < 0 then token_remaining = 0 end
return {req_limit, req_remaining, reset_of(oldest), token_limit, token_remaining, reset_of(oldest)}
"""

# KEYS[1] 凭据哈希；KEYS[2] 分桶哈希；ARGV: tokens
_REFUND_LUA = """
local field = redis.call('HGET', KEYS[1], 'field')
if not field then
  return 0
end
local stored = tonumber(redis.call('HGET', KEYS[1], 'tokens')) or 0
local give = tonumber(ARGV[1])
if give > stored then give = stored end
if give > 0 then
  redis.call('HINCRBY', KEYS[2], field, -give)
end
redis.call('DEL', KEYS[1])
return give
"""


class BucketStore(Protocol):
    """共享账本的存储协议：换 Redis 之外的后端只需实现这三个方法。"""

    async def admit(
        self,
        key: str,
        *,
        req_limit: int,
        token_limit: int,
        tokens: int,
        now: float,
    ) -> Dict[str, Any]: ...

    async def peek(
        self, key: str, *, req_limit: int, token_limit: int, now: float
    ) -> Dict[str, Any]: ...

    async def refund(self, charge_id: str, tokens: int) -> int: ...


def _charge_key(key: str, suffix: str) -> str:
    # 与分桶键同属一个哈希槽：``rl:{endpoint:subject}`` 是槽标签
    return f"{key}:charge:{suffix}"


def _split_charge_id(charge_id: str):
    key, _, suffix = charge_id.rpartition(CHARGE_SEPARATOR)
    if not key or not suffix:
        return None, None
    return key, suffix


class RedisBucketStore:
    """真实实现：两个 Lua 脚本，键都带哈希槽标签，Cluster 下也能跑。"""

    def __init__(self, client: Any, *, window_seconds: int = WINDOW_SECONDS) -> None:
        self._client = client
        self._window = int(window_seconds)

    async def admit(
        self,
        key: str,
        *,
        req_limit: int,
        token_limit: int,
        tokens: int,
        now: float,
    ) -> Dict[str, Any]:
        suffix = uuid.uuid4().hex[:8]
        result = await self._client.eval(
            _ADMIT_LUA,
            2,
            key,
            _charge_key(key, suffix),
            int(now),
            self._window,
            int(req_limit),
            int(token_limit),
            int(max(0, tokens)),
            HASH_TTL_SECONDS,
            CHARGE_TTL_SECONDS,
        )
        allowed, kind, retry, req_limit, req_remaining, req_reset, token_limit, token_remaining, token_reset = result
        return {
            "allowed": bool(int(allowed)),
            "kind": str(kind),
            "retry_after": int(retry),
            "req_limit": int(req_limit),
            "req_remaining": int(req_remaining),
            "req_reset": int(req_reset),
            "token_limit": int(token_limit),
            "token_remaining": int(token_remaining),
            "token_reset": int(token_reset),
            "charge_id": f"{key}{CHARGE_SEPARATOR}{suffix}" if int(allowed) else "",
        }

    async def peek(
        self, key: str, *, req_limit: int, token_limit: int, now: float
    ) -> Dict[str, Any]:
        result = await self._client.eval(
            _PEEK_LUA,
            1,
            key,
            int(now),
            self._window,
            int(req_limit),
            int(token_limit),
        )
        req_limit, req_remaining, req_reset, token_limit, token_remaining, token_reset = result
        return {
            "req_limit": int(req_limit),
            "req_remaining": int(req_remaining),
            "req_reset": int(req_reset),
            "token_limit": int(token_limit),
            "token_remaining": int(token_remaining),
            "token_reset": int(token_reset),
        }

    async def refund(self, charge_id: str, tokens: int) -> int:
        key, suffix = _split_charge_id(charge_id)
        if not key or tokens <= 0:
            return 0
        given = await self._client.eval(
            _REFUND_LUA, 2, _charge_key(key, suffix), key, int(tokens)
        )
        return int(given or 0)


def _snapshot(payload: Dict[str, Any]) -> LimitSnapshot:
    return LimitSnapshot(
        req_limit=int(payload.get("req_limit", 0)),
        req_remaining=int(payload.get("req_remaining", 0)),
        req_reset=int(payload.get("req_reset", 1)),
        token_limit=int(payload.get("token_limit", 0)),
        token_remaining=int(payload.get("token_remaining", 0)),
        token_reset=int(payload.get("token_reset", 1)),
    )


class RedisBucketLimiter:
    """共享账本的限流器：与进程内实现同一套协议，外部无需感知介质。"""

    def __init__(self, store: BucketStore, *, clock=time.time) -> None:
        self._store = store
        self._clock = clock

    async def admit(
        self, key: str, *, req_limit: int, token_limit: int, tokens: int = 0
    ) -> LimitDecision:
        payload = await self._store.admit(
            key,
            req_limit=int(req_limit),
            token_limit=int(token_limit),
            tokens=int(tokens),
            now=self._clock(),
        )
        if not payload.get("allowed", False):
            kind = payload.get("kind") or ""
            return LimitDecision(
                allowed=False,
                kind=KIND_REQUESTS if kind == KIND_REQUESTS else KIND_TOKENS,
                retry_after=int(payload.get("retry_after", 1)),
                snapshot=_snapshot(payload),
            )
        return LimitDecision(
            allowed=True,
            snapshot=_snapshot(payload),
            charge_id=str(payload.get("charge_id") or ""),
        )

    async def peek(
        self, key: str, *, req_limit: int, token_limit: int
    ) -> LimitSnapshot:
        payload = await self._store.peek(
            key,
            req_limit=int(req_limit),
            token_limit=int(token_limit),
            now=self._clock(),
        )
        return _snapshot(payload)

    async def refund(self, charge_id: str, tokens: int) -> None:
        if tokens <= 0 or not charge_id:
            return
        await self._store.refund(charge_id, int(tokens))


def build_redis_limiter(url: str) -> RedisBucketLimiter:
    """按地址建共享账本；没装 redis 客户端时抛 ``QueueUnavailable`` 由装配方降级。"""
    client = create_redis_client(url)
    return RedisBucketLimiter(RedisBucketStore(client))


__all__ = [
    "BucketStore",
    "RedisBucketLimiter",
    "RedisBucketStore",
    "build_redis_limiter",
    "UNLIMITED",
    "Optional",
]