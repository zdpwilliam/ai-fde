"""PostgreSQL 台账后端（决策 E19）。

三件事必须成立：

1. **写入原子**：取链尾、算哈希、插入在同一个事务里，并在事务内持有一把建议锁。
   应用里的 `asyncio.Lock` 只挡得住同一个进程；第二个副本一上线，链就会出现两条
   相同 `prev_hash` 的分叉。
2. **重复投递幂等**：`ON CONFLICT (request_id) DO NOTHING RETURNING id`。
   返回空说明这一条早已入链，调用方据此回填已存在的行号。
3. **失败分类**：连接/超时/池耗尽往下退；唯一冲突当成功；语法/类型/权限错误大声报。
   混成一类的话，「SQL 写错了」会被三级降级悄悄吞进本地文件。

列集合与 `deploy/pg/init/01-audit.sql` 必须一致，`scripts/verify.sh` 会比对。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, List, Optional

from gateway.audit.chain import GENESIS
from gateway.audit.store import AuditWriteError, FatalAuditError

__all__ = ["PgAuditBackend", "PgUnavailable"]

log = logging.getLogger("gateway.audit.pg")

# 事务级建议锁的键：同一套库只服务本服务，键值本身不需要可配置（design 里写明）
ADVISORY_LOCK_KEY = 20261203

# 写入列白名单（D158）。不动态拼键：将来加字段忘了改这里，INSERT 会当场报错，
# 而动态拼键会让新字段静默丢失。
WRITE_COLUMNS = (
    "ts",
    "request_id",
    "actor",
    "role",
    "action",
    "model",
    "prompt_tokens",
    "tokens_out",
    "tokens_source",
    "prompt_sha256",
    "prompt_excerpt",
    "output_sha256",
    "filter_verdict",
    "status",
    "client_ip",
    "cost_micros",
    "price_in_micros",
    "price_out_micros",
    "cost_status",
    "prev_hash",
    "row_hash",
    "prompt_text",
    "output_text",
)

# 读出来时要还原成与内存后端一致的形状
READ_COLUMNS = WRITE_COLUMNS + ("id",)


class PgUnavailable(RuntimeError):
    """连接池拿不到、或数据库暂时不可用。属于「这一级没成」，可以往下退。"""


def _import_psycopg():
    try:
        import psycopg  # noqa: F401
        from psycopg_pool import AsyncConnectionPool  # noqa: F401
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给出可读信息
        raise PgUnavailable(
            "未安装 psycopg[binary,pool]；PG_DSN 已配置但客户端不可用"
        ) from exc
    import psycopg
    from psycopg_pool import AsyncConnectionPool

    return psycopg, AsyncConnectionPool


class PgAuditBackend:
    """基于连接池的只追加后端。

    读路径（导出、验链、汇总）另建一条短命连接、语句超时放宽到 60 秒——
    和写路径共用一个 5 秒超时，十万行的导出必然在第 5 秒被掐断（D166）。
    """

    def __init__(
        self,
        dsn: str,
        *,
        pool_min: int = 1,
        pool_max: int = 5,
        connect_timeout_ms: int = 5000,
        statement_timeout_ms: int = 5000,
        read_timeout_ms: int = 60000,
        acquire_timeout_s: float = 1.0,
        lock_key: int = ADVISORY_LOCK_KEY,
        pool_factory: Optional[Any] = None,
    ) -> None:
        self._dsn = dsn
        self._pool_min = max(1, int(pool_min))
        self._pool_max = max(self._pool_min, int(pool_max))
        self._connect_timeout_ms = max(1, int(connect_timeout_ms))
        self._statement_timeout_ms = max(1, int(statement_timeout_ms))
        self._read_timeout_ms = max(1, int(read_timeout_ms))
        self._acquire_timeout = max(0.05, float(acquire_timeout_s))
        self._lock_key = int(lock_key)
        self._pool_factory = pool_factory
        self._pool: Optional[Any] = None
        self._start_lock = asyncio.Lock()

    # ---- 生命周期 ----
    @property
    def dsn(self) -> str:
        return self._dsn

    async def start(self) -> None:
        """建池并做一次懒连接；连不上只记日志，第一次真正写入时再降级（D150）。"""
        await self._ensure_pool()

    async def close(self) -> None:
        pool, self._pool = self._pool, None
        if pool is None:
            return
        try:
            await pool.close()
        except Exception:  # noqa: BLE001 - 关闭失败不该影响退出
            log.warning("关闭 PG 连接池失败", exc_info=True)

    async def _ensure_pool(self) -> Any:
        if self._pool is not None:
            return self._pool
        async with self._start_lock:
            if self._pool is not None:
                return self._pool
            if self._pool_factory is not None:
                self._pool = self._pool_factory(
                    dsn=self._dsn,
                    min_size=self._pool_min,
                    max_size=self._pool_max,
                    timeout=self._acquire_timeout,
                )
            else:
                _, pool_cls = _import_psycopg()
                self._pool = pool_cls(
                    conninfo=self._dsn,
                    min_size=self._pool_min,
                    max_size=self._pool_max,
                    timeout=self._acquire_timeout,
                    open=False,
                    # 连接超时与语句超时都交给驱动：应用层再包一层 TimedOut 只会多一条分支
                    kwargs={
                        "connect_timeout": self._connect_timeout_ms / 1000.0,
                        "options": f"-c statement_timeout={self._statement_timeout_ms}",
                    },
                )
            opener = getattr(self._pool, "open", None)
            if opener is not None:
                opened = opener(wait=False)
                if asyncio.iscoroutine(opened):
                    await opened
            return self._pool

    async def _connection(self, *, read: bool = False):
        pool = await self._ensure_pool()
        timeout = self._acquire_timeout
        try:
            return pool.connection(timeout=timeout)
        except TypeError:  # 假连接池不接受 timeout 关键字
            return pool.connection()

    async def _read_connection(self):
        """读路径单独开一条短命连接，语句超时放宽到 60 秒（D166）。

        不共用写池：导出十万行会把 5 秒的语句超时撞穿，而写路径又经不起
        把超时放宽——两种需求硬塞在一个池里，只能二选一。
        """
        if self._pool_factory is not None:
            # 假池（测试）不区分读写通道，直接用；这里不该假装验证了真实行为
            return await self._connection()
        psycopg, _ = _import_psycopg()
        try:
            return await psycopg.AsyncConnection.connect(
                self._dsn,
                connect_timeout=self._connect_timeout_ms / 1000.0,
                options=f"-c statement_timeout={self._read_timeout_ms}",
            )
        except Exception as exc:  # noqa: BLE001
            raise self._wrap(exc) from exc

    # ---- 写 ----
    async def last_hash(self) -> str:
        try:
            async with await self._connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "SELECT row_hash FROM audit_log ORDER BY id DESC LIMIT 1"
                    )
                    row = await cur.fetchone()
        except Exception as exc:  # noqa: BLE001
            raise self._wrap(exc) from exc
        return row[0] if row else GENESIS

    async def insert(self, row: Dict[str, Any]) -> None:
        """取链尾、算哈希、插入，三步在同一事务内（D154）。

        唯一冲突不是错误：说明这条账早已入链（重投），回填已存在的行号即可。
        """
        from gateway.audit.chain import compute_row_hash

        values = [self._adapt(column, row) for column in WRITE_COLUMNS]
        placeholders = ", ".join(["%s"] * len(WRITE_COLUMNS))
        columns = ", ".join(WRITE_COLUMNS)
        request_id = str(row.get("request_id") or "")
        if request_id:
            sql = (
                f"INSERT INTO audit_log ({columns}) VALUES ({placeholders}) "
                "ON CONFLICT (request_id) WHERE request_id <> '' DO NOTHING "
                "RETURNING id"
            )
        else:
            sql = f"INSERT INTO audit_log ({columns}) VALUES ({placeholders}) RETURNING id"

        try:
            async with await self._connection() as conn:
                async with conn.transaction():
                    async with conn.cursor() as cur:
                        await cur.execute("SELECT pg_advisory_xact_lock(%s)", (self._lock_key,))
                        await cur.execute(
                            "SELECT row_hash FROM audit_log ORDER BY id DESC LIMIT 1"
                        )
                        found = await cur.fetchone()
                        prev = found[0] if found else GENESIS
                        row["prev_hash"] = prev
                        row["row_hash"] = compute_row_hash(prev, row)
                        params = [self._adapt(c, row) for c in WRITE_COLUMNS]
                        await cur.execute(sql, params)
                        inserted = await cur.fetchone()
        except Exception as exc:  # noqa: BLE001
            row.pop("prev_hash", None)
            row.pop("row_hash", None)
            raise self._wrap(exc) from exc

        if inserted is not None:
            row["id"] = int(inserted[0])
            return
        # 冲突：已经有人在之前写进了同一条账。把它当成成功，只是行号要从库里取。
        existing = await self.find_by_request_id(request_id) if request_id else None
        if existing is None:
            raise AuditWriteError(
                "插入未返回行号且找不到同 request_id 的既有行；台账状态需要人工核对"
            )
        row["id"] = int(existing.get("id") or 0)
        row["prev_hash"] = existing.get("prev_hash")
        row["row_hash"] = existing.get("row_hash")

    # ---- 读 ----
    async def rows(self) -> List[Dict[str, Any]]:
        return [row async for row in self.iter_rows()]

    async def iter_rows(
        self,
        *,
        since: Optional[float] = None,
        until: Optional[float] = None,
        upper_id: Optional[int] = None,
        after_id: Optional[int] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """按 id 升序逐行 yield（服务端游标，内存不随行数增长）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if upper_id is not None:
            clauses.append("id <= %s")
            params.append(int(upper_id))
        if after_id is not None:
            clauses.append("id > %s")
            params.append(int(after_id))
        if since is not None:
            clauses.append("ts >= to_timestamp(%s)")
            params.append(float(since))
        if until is not None:
            clauses.append("ts < to_timestamp(%s)")
            params.append(float(until))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT {', '.join(READ_COLUMNS)} FROM audit_log{where} ORDER BY id"

        try:
            async with await self._read_connection() as conn:
                async with conn.cursor(name="audit_rows") as cur:
                    await cur.execute(sql, params)
                    async for record in cur:
                        yield self._shape(record)
        except Exception as exc:  # noqa: BLE001
            raise self._wrap(exc) from exc

    async def export_meta(
        self,
        *,
        since: Optional[float] = None,
        until: Optional[float] = None,
        upper_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """一次查询给出「多少行、首尾指纹」（D161）：导出不必先把行全读回来。"""
        clauses: List[str] = []
        params: List[Any] = []
        if upper_id is not None:
            clauses.append("id <= %s")
            params.append(int(upper_id))
        if since is not None:
            clauses.append("ts >= to_timestamp(%s)")
            params.append(float(since))
        if until is not None:
            clauses.append("ts < to_timestamp(%s)")
            params.append(float(until))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            "SELECT COUNT(*), "
            "(array_agg(row_hash ORDER BY id ASC))[1], "
            "(array_agg(row_hash ORDER BY id DESC))[1] "
            f"FROM audit_log{where}"
        )
        try:
            async with await self._read_connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(sql, params)
                    record = await cur.fetchone()
        except Exception as exc:  # noqa: BLE001
            raise self._wrap(exc) from exc
        count = int(record[0] or 0) if record else 0
        return {
            "count": count,
            "first_row_hash": str(record[1]) if record and record[1] else None,
            "last_row_hash": str(record[2]) if record and record[2] else None,
        }

    async def find_by_request_id(self, request_id: str) -> Optional[Dict[str, Any]]:
        if not request_id:
            return None
        sql = (
            f"SELECT {', '.join(READ_COLUMNS)} FROM audit_log "
            "WHERE request_id = %s LIMIT 1"
        )
        try:
            async with await self._connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(sql, (request_id,))
                    record = await cur.fetchone()
        except Exception as exc:  # noqa: BLE001
            raise self._wrap(exc) from exc
        return self._shape(record) if record else None

    async def row_hash_at(self, row_id: int) -> Optional[Dict[str, Any]]:
        """取 id 不大于给定值的最新一行，供续验时接上上一段的链尾。"""
        sql = (
            "SELECT id, row_hash FROM audit_log WHERE id <= %s "
            "ORDER BY id DESC LIMIT 1"
        )
        try:
            async with await self._read_connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(sql, (int(row_id),))
                    record = await cur.fetchone()
        except Exception as exc:  # noqa: BLE001
            raise self._wrap(exc) from exc
        if not record:
            return None
        return {"id": int(record[0]), "row_hash": str(record[1])}

    async def aggregate_usage(
        self,
        *,
        actor: str,
        since: Optional[int] = None,
        until: Optional[int] = None,
    ) -> Dict[str, int]:
        clauses = ["actor = %s"]
        params: List[Any] = [actor]
        if since is not None:
            clauses.append("ts >= to_timestamp(%s)")
            params.append(float(since))
        if until is not None:
            clauses.append("ts < to_timestamp(%s)")
            params.append(float(until))
        sql = (
            "SELECT COUNT(*), "
            "COALESCE(SUM(prompt_tokens), 0), "
            "COALESCE(SUM(tokens_out), 0), "
            "COALESCE(SUM(cost_micros), 0) "
            f"FROM audit_log WHERE {' AND '.join(clauses)}"
        )
        try:
            async with await self._read_connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(sql, params)
                    record = await cur.fetchone()
        except Exception as exc:  # noqa: BLE001
            raise self._wrap(exc) from exc
        record = record or (0, 0, 0, 0)
        return {
            "requests": int(record[0] or 0),
            "prompt_tokens": int(record[1] or 0),
            "completion_tokens": int(record[2] or 0),
            "cost_micros": int(record[3] or 0),
        }

    # ---- 转换与错误分类 ----
    @staticmethod
    def _adapt(column: str, row: Dict[str, Any]) -> Any:
        value = row.get(column)
        if column == "ts":
            return _as_datetime(value)
        if column == "client_ip":
            text = "" if value is None else str(value)
            return text or None
        if column in ("prompt_text", "output_text"):
            return value if isinstance(value, str) else None
        if column in ("prompt_tokens", "tokens_out", "cost_micros", "price_in_micros",
                      "price_out_micros", "status"):
            return int(value or 0)
        return "" if value is None else str(value)

    @staticmethod
    def _shape(record: Any) -> Dict[str, Any]:
        """把库里的一行还原成「与内存后端逐字段同形」的行。

        这不是洁癖：哈希链是对**行内容**求摘要的，同一行在两种介质上
        只要有一个字段的形状不同（比如 `client_ip` 一个是空串一个是 NULL、
        正文没写时内存里压根没这个键），复算出来的 row_hash 就对不上，
        验链会以「本行内容被改写」为由报假警——而实际上什么都没被改。
        E19 的口径是「换的是介质，不是语义」，这句话必须在这一层兑现。
        """
        row = dict(zip(READ_COLUMNS, record))
        ts = row.get("ts")
        if isinstance(ts, datetime):
            # 统一成 UTC 的 ISO 文本：写进去时用的是 UTC，读出来若跟着会话
            # 时区走，同一行的 ts 文本会变，链式哈希必然对不上。
            if ts.tzinfo is not None:
                ts = ts.astimezone(timezone.utc)
            row["ts"] = ts.isoformat(timespec="seconds")
        if row.get("id") is not None:
            row["id"] = int(row["id"])
        # 缺失地址：内存里是空串，库里是 NULL —— 统一成空串
        if row.get("client_ip") is None:
            row["client_ip"] = ""
        # 正文没落库时内存里没有这个键，库里是 NULL —— 统一成「没有这个键」
        for key in ("prompt_text", "output_text"):
            if row.get(key) is None:
                row.pop(key, None)
        return row

    @staticmethod
    def _wrap(exc: BaseException) -> BaseException:
        """把驱动异常翻译成两类：可降级的、以及必须大声报的（D159）。"""
        name = type(exc).__name__
        # 唯一冲突：不是失败，交给 insert 走「已入链」分支；走到这里说明是别的冲突
        if "PoolTimeout" in name or "OperationalError" in name or "InterfaceError" in name:
            return PgUnavailable(f"PG 暂时不可用（{name}）：{exc}")
        if "ProgrammingError" in name or "DataError" in name or "Privilege" in name:
            log.error("PG 后端出现编程类错误，不降级", exc_info=True)
            return FatalAuditError(f"PG 后端错误（{name}）：{exc}")
        return AuditWriteError(f"PG 后端异常（{name}）：{exc}")


def _as_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    text = str(value or "")
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now().astimezone()
