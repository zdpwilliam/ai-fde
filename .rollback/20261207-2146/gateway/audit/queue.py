"""审计投递队列：台账的第二个容器。

## 为什么是消息队列，而不是「再开一张 PG 表」

用 PG 表当待补队列看起来零成本——反正已经有 PG 了。但它的故障域和台账**完全重合**：
PG 整体故障时，待补表会跟着一起消失，而 PG 挂掉恰恰是最需要外部通道的时刻。
队列的价值不在「异步」，在**故障域隔离**（D101）。

## 投递载荷

和本地待补文件同口径：业务事实整行（含正文，D114），**不含** `prev_hash` / `row_hash` /
`seq` / `attempts`——链值必须在真正入链那一刻现算（D55），带进队列只会误导补录者。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Protocol

__all__ = [
    "AuditQueue",
    "QueueMessage",
    "QueueUnavailable",
    "RedisStreamQueue",
    "create_redis_client",
    "DEFAULT_STREAM",
    "DEFAULT_GROUP",
    "DEFAULT_MAXLEN",
    "DEFAULT_TIMEOUT_MS",
]

log = logging.getLogger("gateway.audit.queue")

DEFAULT_STREAM = "audit:pending"
DEFAULT_GROUP = "audit-worker"
DEFAULT_MAXLEN = 100_000
DEFAULT_TIMEOUT_MS = 200

_PAYLOAD_FIELD = "payload"


class QueueUnavailable(RuntimeError):
    """队列这一级不可用：连不上、超时、或 redis 客户端没装。"""


@dataclass(slots=True)
class QueueMessage:
    msg_id: str
    record: Dict[str, Any]


class AuditQueue(Protocol):
    async def publish(self, record: Dict[str, Any]) -> bool:
        """投递一条待补记录；返回是否落定，失败抛 QueueUnavailable。"""

    async def pending(self) -> int:
        """队列里还有多少条没被消费掉。"""

    async def claim(self, *, count: int, consumer: str) -> List[QueueMessage]:
        """认领至多 count 条消息（XREADGROUP）。"""

    async def ack(self, msg_id: str) -> None:
        """确认并删除一条消息（XACK + XDEL）。"""

    async def close(self) -> None:
        """释放连接。"""


def create_redis_client(
    url: str, *, timeout_ms: int = DEFAULT_TIMEOUT_MS
) -> Any:
    """建一个 redis 异步客户端。

    延迟 import：没装 `redis` 时整个模块仍可被单测导入（`FakeQueue` 不需要它）。
    """
    try:  # pragma: no cover - 依赖是否安装取决于环境
        import redis.asyncio as redis_asyncio
    except ImportError as exc:  # pragma: no cover
        raise QueueUnavailable(
            "未安装 redis 客户端；请 pip install 'redis>=5.0' 或把 "
            "AUDIT_QUEUE_URL 留空改用本地待补"
        ) from exc
    return redis_asyncio.from_url(
        url,
        decode_responses=True,
        socket_timeout=timeout_ms / 1000.0,
        socket_connect_timeout=timeout_ms / 1000.0,
    )


class RedisStreamQueue:
    """基于 Redis Stream 的实现。

    - 投递：`XADD` + `MAXLEN ~`（近似裁剪，D108），写入受超时约束（D118）
    - 消费：单消费者组 `XREADGROUP`（D106），`XACK` 后立刻 `XDEL`
    - `pending()` 用 `XLEN` 近似：**因为确认即删除**，长度就等于「还没入链的条数」
    """

    def __init__(
        self,
        client: Any,
        *,
        stream: str = DEFAULT_STREAM,
        group: str = DEFAULT_GROUP,
        maxlen: int = DEFAULT_MAXLEN,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        clock: Optional[Any] = None,
    ) -> None:
        self._client = client
        self._stream = stream
        self._group = group
        self._maxlen = max(1, int(maxlen))
        self._timeout = max(1, int(timeout_ms)) / 1000.0
        self._clock = clock
        self._group_ready = False

    async def _ensure_group(self) -> None:
        if self._group_ready:
            return
        try:
            await self._client.xgroup_create(
                self._stream, self._group, id="0", mkstream=True
            )
        except Exception as exc:  # noqa: BLE001 - 已存在也算就绪
            if "BUSYGROUP" not in str(exc):
                raise QueueUnavailable(f"建消费组失败：{type(exc).__name__}: {exc}") from exc
        self._group_ready = True

    async def publish(self, record: Dict[str, Any]) -> bool:
        payload = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        try:
            await self._client.xadd(
                self._stream,
                {_PAYLOAD_FIELD: payload},
                maxlen=self._maxlen,
                approximate=True,
            )
        except Exception as exc:  # noqa: BLE001 - 任何失败都算这一级没成
            raise QueueUnavailable(f"投递失败：{type(exc).__name__}: {exc}") from exc
        return True

    async def pending(self) -> int:
        try:
            return int(await self._client.xlen(self._stream))
        except Exception as exc:  # noqa: BLE001
            raise QueueUnavailable(f"读队列长度失败：{type(exc).__name__}: {exc}") from exc

    async def claim(self, *, count: int, consumer: str) -> List[QueueMessage]:
        await self._ensure_group()
        try:
            reply = await self._client.xreadgroup(
                self._group,
                consumer,
                {self._stream: ">"},
                count=max(1, int(count)),
            )
        except Exception as exc:  # noqa: BLE001
            raise QueueUnavailable(f"认领失败：{type(exc).__name__}: {exc}") from exc
        out: List[QueueMessage] = []
        for _stream, entries in reply or []:
            for msg_id, fields in entries:
                raw = (fields or {}).get(_PAYLOAD_FIELD)
                if not raw:
                    out.append(QueueMessage(msg_id=msg_id, record={}))
                    continue
                try:
                    out.append(QueueMessage(msg_id=msg_id, record=json.loads(raw)))
                except json.JSONDecodeError:
                    # 坏载荷交给上层判失败：由 worker 计次并转死信，不在这里静默丢
                    out.append(QueueMessage(msg_id=msg_id, record={}))
        return out

    async def ack(self, msg_id: str) -> None:
        try:
            await self._client.xack(self._stream, self._group, msg_id)
            await self._client.xdel(self._stream, msg_id)
        except Exception as exc:  # noqa: BLE001
            raise QueueUnavailable(f"确认失败：{type(exc).__name__}: {exc}") from exc

    async def close(self) -> None:
        close = getattr(self._client, "aclose", None) or getattr(self._client, "close", None)
        if close is not None:
            try:
                await close()
            except Exception:  # noqa: BLE001 - 关连接失败不值得上抛
                log.warning("关闭队列连接失败", exc_info=True)
