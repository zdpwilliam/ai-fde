"""只追加审计日志。

三个必须成立的性质（对应决策 E3/E4）：
1. 只追加：接口上不提供 update/delete；PostgreSQL 侧再叠加 REVOKE UPDATE/DELETE 兜底。
2. 内容最小化：默认只落 sha256 + 前 128 字摘要，全文由 FULL_AUDIT_TEXT 显式开启。
3. 篡改可检出：verify_chain 逐行重算，返回**首个**坏行而不是一句「校验失败」——
   运维要能拿着行号去比对备份。

并发：append 用 asyncio.Lock 串行化，否则两个请求同时读 last_hash 会写出两条
prev 相同的行，链立刻出现分叉。
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Protocol

from gateway.audit.chain import GENESIS, compute_row_hash, sha256_text
from gateway.billing import NOT_BILLED
from gateway.usage import SOURCE_ESTIMATE
import logging

from gateway.audit.queue import AuditQueue, QueueUnavailable
from gateway.audit.spool import AuditSpool, ReplayReport, SpoolUnavailable

__all__ = [
    "AuditBackend",
    "InMemoryAuditBackend",
    "AuditLog",
    "ChainReport",
    "AuditWriteError",
    "FatalAuditError",
    "AuditSpool",
    "ReplayReport",
    "SpoolUnavailable",
]


log = logging.getLogger("gateway.audit")


class AuditWriteError(RuntimeError):
    """审计写不进去。

    调用方必须据此**拒绝本次推理**（fail-closed）。先返回答案再补审计，
    等于给了一条「审计库挂了就能无痕用模型」的后门——故障注入 T16 会验证这一点。
    """


class FatalAuditError(AuditWriteError):
    """写不进去，而且**不该降级**：SQL 写错了、类型不对、没权限。

    这类错误往队列或本地文件里塞只会让账反复失败，而真因（列名、类型、授权）
    被掩盖在一堆待补记录里。`AuditLog.append` 见到 `fatal` 直接往上抛（D159）。
    """

    fatal = True


class AuditBackend(Protocol):
    async def last_hash(self) -> str: ...

    async def insert(self, row: Dict[str, Any]) -> None: ...
    # 约定：实现若知道自增主键，须把它回填到 row["id"]，调用方要用它做响应头里的审计号。

    # 可选能力：能按 request_id 查已入链行时，重复投递可被直接判为已完成（D105）。
    # 没有这个方法的实现，就靠主库唯一索引抛错来兜住重投。
    async def find_by_request_id(self, request_id: str) -> Optional[Dict[str, Any]]: ...

    async def rows(self) -> List[Dict[str, Any]]: ...


@dataclass(slots=True)
class InMemoryAuditBackend:
    """演示与测试用。生产用 PostgreSQL，见 deploy/pg/init/01-audit.sql。"""

    _rows: List[Dict[str, Any]] = field(default_factory=list)

    async def last_hash(self) -> str:
        return self._rows[-1]["row_hash"] if self._rows else GENESIS

    async def insert(self, row: Dict[str, Any]) -> None:
        # 复制一份存进台账（避免调用方后续改动污染已落库的行），
        # 但主键要回填给调用方——响应头里的 X-Gateway-Audit-Id 就是它，
        # 不给回去的话那个头永远是 0，指向不了任何一行。
        stored = dict(row)
        stored["id"] = len(self._rows) + 1
        self._rows.append(stored)
        row["id"] = stored["id"]

    async def find_by_request_id(self, request_id: str) -> Optional[Dict[str, Any]]:
        for existing in self._rows:
            if existing.get("request_id") == request_id:
                return dict(existing)
        return None

    async def rows(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._rows]

    # 仅供测试模拟「有人绕过应用直接改库」
    def tamper(self, index: int, **changes: Any) -> None:
        self._rows[index].update(changes)

    def delete(self, index: int) -> None:
        del self._rows[index]


@dataclass(slots=True)
class ChainReport:
    ok: bool
    checked: int
    first_bad_index: Optional[int] = None
    first_bad_id: Optional[int] = None
    reason: str = ""
    # 本次验到的最大行号：续验的客户端据此决定下一次的 `after_id`（D165）
    last_id: int = 0

    @property
    def message(self) -> str:
        if self.ok:
            return f"链完整，共校验 {self.checked} 行"
        return f"第 {self.first_bad_index} 行（id={self.first_bad_id}）起断裂：{self.reason}"


class AuditLog:
    def __init__(
        self,
        backend: AuditBackend,
        *,
        full_text: bool = False,
        excerpt_len: int = 128,
        now: Optional[Any] = None,
        spool: "Optional[AuditSpool]" = None,
        queue: "Optional[AuditQueue]" = None,
    ) -> None:
        if excerpt_len < 0:
            raise ValueError("excerpt_len 不能为负；0 表示只存哈希、完全不存文本")
        self._backend = backend
        self._full_text = full_text
        self._excerpt_len = excerpt_len
        self._now = now or (lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
        self._lock = asyncio.Lock()
        self._spool = spool
        self._queue = queue

    # ---- 写 ----
    async def append(
        self,
        *,
        actor: str,
        role: str,
        action: str,
        model: str,
        prompt: str,
        output: str = "",
        tokens_in: int = 0,
        tokens_out: int = 0,
        tokens_source: str = SOURCE_ESTIMATE,
        cost_micros: int = 0,
        price_in_micros: int = 0,
        price_out_micros: int = 0,
        cost_status: str = NOT_BILLED,
        status: int = 200,
        filter_verdict: str = "",
        client_ip: str = "",
        request_id: str = "",
        full_text: Optional[bool] = None,
    ) -> Dict[str, Any]:
        async with self._lock:
            row: Dict[str, Any] = {
                "ts": self._now(),
                "request_id": request_id,
                "actor": actor,
                "role": role,
                "action": action,
                "model": model,
                "prompt_tokens": int(tokens_in),
                "tokens_out": int(tokens_out),
                "tokens_source": tokens_source,
                # 计费四列：不进哈希（chain.BILLING_COLUMNS），但必须随行落库——
                # 只存金额不存单价，半年后就说不清「这笔钱按什么价算的」
                "cost_micros": max(0, int(cost_micros)),
                "price_in_micros": max(0, int(price_in_micros)),
                "price_out_micros": max(0, int(price_out_micros)),
                "cost_status": cost_status,
                "prompt_sha256": sha256_text(prompt),
                "prompt_excerpt": self._excerpt(prompt),
                "output_sha256": sha256_text(output),
                "filter_verdict": filter_verdict,
                "status": int(status),
                "client_ip": client_ip,
            }
            # 限流留痕显式关掉正文：被刷时台账体积不能随攻击量膨胀
            include_full_text = self._full_text if full_text is None else bool(full_text)
            if include_full_text:
                row["prompt_text"] = prompt
                row["output_text"] = output
            # 第一级：主库。成功就结束——正常路径一次本地磁盘调用都没有
            try:
                prev = await self._backend.last_hash()
            except Exception as exc:  # noqa: BLE001 - 主库任何异常都算这一级没成
                if getattr(exc, "fatal", False):
                    raise
                return await self._degrade(row, exc)

            row["prev_hash"] = prev
            row["row_hash"] = compute_row_hash(prev, row)
            try:
                await self._backend.insert(row)
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "fatal", False):
                    # 链值已经算过但这一行没落库；往上抛之前先擦掉，免得调用方误用
                    row.pop("prev_hash", None)
                    row.pop("row_hash", None)
                    raise
                # 链值已经算过但这一行没落库，带进待补只会误导补录者
                row.pop("prev_hash", None)
                row.pop("row_hash", None)
                return await self._degrade(row, exc)
            return row

    async def _degrade(self, row: Dict[str, Any], exc: BaseException) -> Dict[str, Any]:
        """主库之后的降级链：队列 → 本地待补；三级都失败才抛 AuditWriteError（→ 503）。

        串行降级（D103）：第一条走通就停。代价是「投进队列后不再落本地文件」，
        所以队列丢消息时那条账就真的没了——这一条写进了 docs 的已知缺口。
        """
        queued_exc: Optional[BaseException] = None
        if self._queue is not None:
            try:
                await self._queue.publish(row)
            except Exception as queue_exc:  # noqa: BLE001 - 这一级任何失败都往下退
                # 不限定 QueueUnavailable：客户端实现有 bug 也不该让请求 500，
                # 那就从「审计写不进去」变成了「审计代码写错了」。
                log.warning("投递队列失败，继续退回本地待补", exc_info=True)
                queued_exc = queue_exc
            else:
                row["id"] = 0
                return row

        if self._spool is None:
            reason = f"{type(exc).__name__}: {exc}"
            if queued_exc is not None:
                reason = f"{reason} / 队列不可用：{queued_exc}"
            raise AuditWriteError(
                f"审计写入失败且未配置本地待补：{reason}"
            ) from exc
        try:
            await self._spool.write(row)
        except SpoolUnavailable as spool_exc:
            raise AuditWriteError(
                f"审计写入失败，队列与本地待补都不可用：{type(exc).__name__} / "
                f"{type(queued_exc).__name__ if queued_exc else '未配置队列'} / {spool_exc}"
            ) from spool_exc
        # 没有主库行号：响应头里的审计号只能是 0（D56），客户端据此知道「账还在外面」
        row["id"] = 0
        return row

    async def commit_queued(self, record: Dict[str, Any]) -> Optional[int]:
        """把一条队列消息入链，且同一 `request_id` 只入一次（D104/D105）。

        「至少一次」投递意味着重复是正常现象：先查一次，查到就当作已完成。
        没有查询能力的 backend 就靠主库唯一索引抛错，由 worker 识别为已入链。
        """
        request_id = str(record.get("request_id") or "")
        async with self._lock:
            if request_id:
                finder = getattr(self._backend, "find_by_request_id", None)
                if finder is not None and await finder(request_id) is not None:
                    return None
            return await self._commit_spooled(record)

    async def _commit_spooled(self, record: Dict[str, Any]) -> Optional[int]:
        """把一条待补记录插到当前链尾——链值在这一刻现算（D55）。"""
        body = {
            k: v
            for k, v in record.items()
            if k not in ("seq", "attempts", "_raw", "prev_hash", "row_hash")
        }
        prev = await self._backend.last_hash()
        body["prev_hash"] = prev
        body["row_hash"] = compute_row_hash(prev, body)
        await self._backend.insert(body)
        return body.get("id")

    # ---- 待补：读与补录 ----
    async def aggregate_usage(
        self,
        *,
        actor: str,
        since: Optional[int] = None,
        until: Optional[int] = None,
    ) -> Dict[str, int]:
        """按主体汇总用量与金额（D129）。

        只统计**已入链**的行：还在待补里的账尚未确定，计进汇总会让数字来回跳。
        时间窗用行内 `ts`（ISO 文本）换算成 epoch 再比，认不出的行一律跳过——
        宁可少算一条，也不要把它算进全量。

        PG 后端有自己的聚合实现（一条 SQL），这里直接委派；内存后端保留逐行版本，
        让测试与非 PG 部署的行为完全一致。
        """
        aggregate = getattr(self._backend, "aggregate_usage", None)
        if aggregate is not None:
            return await aggregate(actor=actor, since=since, until=until)
        rows = await self._backend.rows()
        requests = prompt_tokens = completion_tokens = cost_micros = 0
        for row in rows:
            if str(row.get("actor", "")) != actor:
                continue
            if since is not None or until is not None:
                epoch = self._row_epoch(row)
                if epoch is None:
                    continue
                if since is not None and epoch < since:
                    continue
                if until is not None and epoch >= until:
                    continue
            requests += 1
            prompt_tokens += int(row.get("prompt_tokens") or 0)
            completion_tokens += int(row.get("tokens_out") or 0)
            cost_micros += int(row.get("cost_micros") or 0)
        return {
            "requests": requests,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost_micros": cost_micros,
        }

    async def pending(self) -> int:
        """本地待补 + 队列待补（D110）。

        队列读不到时只报本地数并记日志——`pending` 是诊断口径，
        不能因为队列抖动把这个接口变成 5xx。
        """
        local = await self._spool.count() if self._spool is not None else 0
        queued = 0
        if self._queue is not None:
            try:
                queued = await self._queue.pending()
            except QueueUnavailable:
                log.warning("读队列待补条数失败，pending 只含本地待补", exc_info=True)
        return int(local) + int(queued)

    @staticmethod
    def _row_epoch(row: Dict[str, Any]) -> Optional[float]:
        """把行的 `ts`（ISO 字符串或 epoch 数字）转成 epoch 秒。

        台账里的 `ts` 是可读的 ISO 文本（给人看），而导出的时间窗参数是
        epoch（好比较、好拼 URL）。两种都接受，认不出的返回 None——
        认不出就不进窗，而不是当成 0 悄悄混进「从远古到现在」。
        """
        raw = row.get("ts")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        if isinstance(raw, str) and raw:
            text = raw.replace("Z", "+00:00")
            try:
                return datetime.fromisoformat(text).timestamp()
            except ValueError:
                return None
        return None

    async def stream_rows(
        self,
        *,
        since: Optional[float] = None,
        until: Optional[float] = None,
        upper_id: Optional[int] = None,
        after_id: Optional[int] = None,
    ):
        """逐行产出主库行；后端支持流式就读流式，否则退回一次性读取。

        验链与导出都走这里：百万行台账上，一次性 `rows()` 会把整张表拉进内存。
        """
        iterator = getattr(self._backend, "iter_rows", None)
        if iterator is not None:
            async for row in iterator(
                since=since, until=until, upper_id=upper_id, after_id=after_id
            ):
                yield row
            return
        for row in await self.iter_rows(
            since=since, until=until, upper_id=upper_id, after_id=after_id
        ):
            yield row

    async def iter_rows(
        self, *, since: Optional[float] = None, until: Optional[float] = None,
        upper_id: Optional[int] = None, after_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """按 id 升序返回主库行（左闭右开时间窗），供导出使用。

        只读主库、不碰 spool：待补行没有 prev_hash/row_hash，混进导出件会让
        第三方在那一行必然失败，而失败原因与「篡改」不可区分。
        `upper_id` 是导出开始时的快照上界，保证 meta 的条数与末行指纹自洽。
        """
        rows = await self._backend.rows()
        picked = []
        for row in rows:
            if upper_id is not None and int(row.get("id") or 0) > upper_id:
                continue
            if after_id is not None and int(row.get("id") or 0) <= after_id:
                continue
            if since is not None or until is not None:
                ts = self._row_epoch(row)
                if ts is None:
                    continue
                if since is not None and ts < since:
                    continue
                if until is not None and ts >= until:
                    continue
            picked.append(row)
        picked.sort(key=lambda r: int(r.get("id") or 0))
        return picked

    async def snapshot_id(self) -> int:
        """当前主库最大 id；导出用它划定「这一刻」的边界。"""
        rows = await self._backend.rows()
        return max((int(r.get("id") or 0) for r in rows), default=0)

    async def replay(self, *, limit: Optional[int] = None) -> ReplayReport:
        """补录。与 append 共用同一把锁，防止两边读到同一链尾写出分叉。"""
        if self._spool is None:
            return ReplayReport(note="未配置本地待补目录")
        async with self._lock:
            return await self._spool.replay(self._commit_spooled, limit=limit)

    def _excerpt(self, text: str) -> str:
        if self._excerpt_len == 0:
            return ""
        return " ".join(text.split())[: self._excerpt_len]

    # ---- 校验 ----
    async def _prev_hash_at(self, row_id: int) -> Optional[str]:
        """取 `id == row_id` 那一行的 `row_hash`，作为续验的起点。

        起点必须严格存在：`after_id` 指向一个已经被删掉的行时，续验不能
        「从下一条接着验」——那会把删除这件事悄悄放过。
        """
        reader = getattr(self._backend, "row_hash_at", None)
        if reader is not None:
            found = await reader(row_id)
            if found is None or int(found.get("id") or 0) != int(row_id):
                return None
            return str(found.get("row_hash") or "")
        last: Optional[Dict[str, Any]] = None
        async for row in self.stream_rows(upper_id=row_id):
            last = row
        if last is None or int(last.get("id") or 0) != int(row_id):
            return None
        return str(last.get("row_hash") or "")

    async def export_meta(
        self,
        *,
        since: Optional[float] = None,
        until: Optional[float] = None,
        upper_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """导出件的 meta 素材：条数与首尾指纹。后端能一次查完就不逐行扫。"""
        reader = getattr(self._backend, "export_meta", None)
        if reader is not None:
            return await reader(since=since, until=until, upper_id=upper_id)
        count = 0
        first: Optional[str] = None
        last: Optional[str] = None
        async for row in self.stream_rows(since=since, until=until, upper_id=upper_id):
            count += 1
            if first is None:
                first = str(row.get("row_hash") or "") or None
            last = str(row.get("row_hash") or "") or None
        return {"count": count, "first_row_hash": first, "last_row_hash": last}

    async def verify_chain(self, *, after_id: Optional[int] = None) -> ChainReport:
        """逐行重算（D163）；`after_id` 左开，支持分段续验（D165）。

        内存只留上一行的哈希——百万行台账也不会把进程撑爆。
        """
        start = int(after_id or 0)
        prev = GENESIS
        if start > 0:
            seeded = await self._prev_hash_at(start)
            if seeded is None:
                return ChainReport(
                    ok=False,
                    checked=0,
                    first_bad_index=0,
                    first_bad_id=start,
                    reason=f"续验起点缺失：id={start} 那一行不存在（被删除或从未写入）",
                    last_id=start,
                )
            prev = seeded

        checked = 0
        last_id = start
        async for row in self.stream_rows(after_id=start or None):
            if row.get("prev_hash") != prev:
                return ChainReport(
                    ok=False,
                    checked=checked,
                    first_bad_index=checked,
                    first_bad_id=row.get("id"),
                    reason="prev_hash 与上一行 row_hash 不一致（该行之前有行被删除或插入）",
                    last_id=last_id,
                )
            recomputed = compute_row_hash(prev, row)
            if recomputed != row.get("row_hash"):
                return ChainReport(
                    ok=False,
                    checked=checked,
                    first_bad_index=checked,
                    first_bad_id=row.get("id"),
                    reason="row_hash 与本行内容不符（本行内容被改写）",
                    last_id=last_id,
                )
            prev = row["row_hash"]
            checked += 1
            last_id = int(row.get("id") or last_id)
        return ChainReport(ok=True, checked=checked, last_id=last_id)
