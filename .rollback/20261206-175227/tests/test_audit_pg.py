"""PG 审计后端。

没有可用的 PG（docker 在沙箱里连不上），所以这里测的是**我们发出去的 SQL 形状**
与**失败分类**：列白名单、事务里的建议锁、幂等回填、三类失败各自落到哪一级。
真实驱动的行为由 ``tests/test_audit_pg_integration.py`` 在配了 ``PG_DSN`` 时补。
"""

from __future__ import annotations

import asyncio
import datetime as dt
from collections import deque
from typing import Any, Deque, Dict, List, Optional

import pytest

from gateway.audit.pg import (
    PgAuditBackend,
    PgUnavailable,
    READ_COLUMNS,
    WRITE_COLUMNS,
)
from gateway.audit.store import AuditWriteError, FatalAuditError


class FakeCursor:
    def __init__(self, conn: "FakeConn", name: Optional[str] = None) -> None:
        self.conn = conn
        self.name = name
        self._one: Any = None
        self._rows: List[Any] = []

    async def __aenter__(self) -> "FakeCursor":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        self.conn.log.append((sql, params))
        if self.conn.fail is not None:
            raise self.conn.fail
        result = self.conn.results.popleft() if self.conn.results else None
        if isinstance(result, list):
            self._rows = result
            self._one = None
        else:
            self._one = result
            self._rows = []

    async def fetchone(self) -> Any:
        return self._one

    def __aiter__(self):
        async def gen():
            for row in self._rows:
                yield row

        return gen()


class FakeConn:
    def __init__(self) -> None:
        self.log: List[Any] = []
        self.results: Deque[Any] = deque()
        self.fail: Optional[BaseException] = None
        self.committed = 0

    def cursor(self, name: Optional[str] = None) -> FakeCursor:
        return FakeCursor(self, name)

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc: Any) -> bool:
                conn.committed += 1
                return False

        return _Tx()


class _CM:
    def __init__(self, value: Any) -> None:
        self.value = value

    async def __aenter__(self) -> Any:
        return self.value

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class FakePool:
    def __init__(self, conn: FakeConn, *, fail: Optional[BaseException] = None) -> None:
        self.conn = conn
        self.fail = fail
        self.opened = False
        self.closed = False

    async def open(self, wait: bool = False) -> None:
        self.opened = True

    async def close(self) -> None:
        self.closed = True

    def connection(self, timeout: Optional[float] = None):
        if self.fail is not None:
            raise self.fail
        return _CM(self.conn)


def make_row(**over: Any) -> Dict[str, Any]:
    row: Dict[str, Any] = {column: None for column in WRITE_COLUMNS}
    row.update(
        {
            "ts": "2026-12-03T12:00:00+00:00",
            "request_id": "req-1",
            "actor": "u",
            "role": "tenant-user",
            "action": "chat",
            "model": "qwen32b-awq",
            "prompt_tokens": 10,
            "tokens_out": 5,
            "tokens_source": "upstream",
            "prompt_sha256": "a" * 64,
            "prompt_excerpt": "你好",
            "output_sha256": "b" * 64,
            "filter_verdict": "clean",
            "status": 200,
            "client_ip": "",
            "cost_micros": 0,
            "price_in_micros": 2000,
            "price_out_micros": 8000,
            "cost_status": "estimated",
            "prompt_text": None,
            "output_text": None,
        }
    )
    row.update(over)
    return row


def backend(conn: FakeConn, **kwargs: Any) -> PgAuditBackend:
    pool = FakePool(conn)
    return PgAuditBackend("postgresql://x/y", pool_factory=lambda **_: pool, **kwargs)


class TestInsert:
    def test_single_transaction_with_advisory_lock_then_hash_then_insert(self):
        conn = FakeConn()
        conn.results = deque([None, ("hash-prev",), (7,)])
        row = make_row()

        asyncio.run(backend(conn).insert(row))

        sqls = [sql for sql, _ in conn.log]
        assert sqls[0].startswith("SELECT pg_advisory_xact_lock")
        assert "ORDER BY id DESC LIMIT 1" in sqls[1]
        assert sqls[2].startswith("INSERT INTO audit_log (")
        assert "RETURNING id" in sqls[2]
        assert conn.committed == 1  # 三步同事务（D154）
        assert row["id"] == 7
        assert row["prev_hash"] == "hash-prev"
        assert len(row["row_hash"]) == 64

    def test_empty_table_chains_from_genesis(self):
        conn = FakeConn()
        conn.results = deque([None, None, (1,)])
        row = make_row()

        asyncio.run(backend(conn).insert(row))

        assert row["prev_hash"] == "0" * 64

    def test_columns_are_explicit_never_star(self):
        conn = FakeConn()
        conn.results = deque([None, None, (1,)])

        asyncio.run(backend(conn).insert(make_row()))

        for sql, _ in conn.log:
            assert "SELECT *" not in sql.upper()
        insert_sql = conn.log[2][0]
        for column in ("prompt_text", "output_text", "tokens_source", "cost_micros"):
            assert column in insert_sql

    def test_client_ip_empty_becomes_null(self):
        conn = FakeConn()
        conn.results = deque([None, None, (1,)])

        asyncio.run(backend(conn).insert(make_row(client_ip="")))

        params = conn.log[2][1]
        assert params[WRITE_COLUMNS.index("client_ip")] is None

    def test_ts_string_becomes_datetime(self):
        conn = FakeConn()
        conn.results = deque([None, None, (1,)])

        asyncio.run(backend(conn).insert(make_row()))

        params = conn.log[2][1]
        assert isinstance(params[WRITE_COLUMNS.index("ts")], dt.datetime)

    def test_conflict_backfills_id_of_existing_row(self):
        conn = FakeConn()
        existing = {column: None for column in READ_COLUMNS}
        existing.update(
            {"id": 42, "request_id": "req-1", "prev_hash": "p", "row_hash": "h"}
        )
        conn.results = deque([None, None, None, tuple(existing[c] for c in READ_COLUMNS)])
        row = make_row()

        asyncio.run(backend(conn).insert(row))

        assert row["id"] == 42
        assert row["prev_hash"] == "p"
        assert row["row_hash"] == "h"

    def test_conflict_without_existing_row_is_an_error(self):
        conn = FakeConn()
        conn.results = deque([None, None, None, None])

        with pytest.raises(AuditWriteError):
            asyncio.run(backend(conn).insert(make_row()))


class TestFailureClassification:
    def test_pool_timeout_degrades(self):
        class PoolTimeout(Exception):
            pass

        be = PgAuditBackend(
            "postgresql://x/y", pool_factory=lambda **_: FakePool(FakeConn(), fail=PoolTimeout())
        )
        with pytest.raises(PgUnavailable):
            asyncio.run(be.last_hash())

    def test_programming_error_is_fatal(self):
        class ProgrammingError(Exception):
            pass

        conn = FakeConn()
        conn.fail = ProgrammingError("column does not exist")
        with pytest.raises(FatalAuditError):
            asyncio.run(backend(conn).insert(make_row()))

    def test_operational_error_degrades(self):
        class OperationalError(Exception):
            pass

        conn = FakeConn()
        conn.fail = OperationalError("server closed the connection")
        with pytest.raises(PgUnavailable):
            asyncio.run(backend(conn).insert(make_row()))

    def test_unknown_error_is_not_silently_degraded(self):
        conn = FakeConn()
        conn.fail = RuntimeError("boom")
        with pytest.raises(AuditWriteError):
            asyncio.run(backend(conn).insert(make_row()))


class TestReads:
    def test_iter_rows_shapes_ts_back_to_iso_and_keeps_id(self):
        conn = FakeConn()
        record = {column: None for column in READ_COLUMNS}
        record.update(
            {
                "id": 3,
                "ts": dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc),
                "request_id": "r",
                "actor": "u",
                "prompt_tokens": 1,
                "tokens_out": 2,
            }
        )
        conn.results = deque([[tuple(record[c] for c in READ_COLUMNS)]])

        rows = asyncio.run(_collect(backend(conn).iter_rows()))

        assert rows[0]["id"] == 3
        assert rows[0]["ts"].startswith("2026-12-03T12:00:00")
        # 正文列为 NULL 时要「没有这个键」，与内存后端同形（E19：换介质不换语义）：
        # 内存后端只在 FULL_AUDIT_TEXT 开启时才带 prompt_text/output_text，
        # 库里留着 NULL 键会让复算 row_hash 对不上 → 验链报「本行内容被改写」的假警。
        assert "prompt_text" not in rows[0]
        assert "output_text" not in rows[0]

    def test_iter_rows_keeps_body_columns_when_present(self):
        conn = FakeConn()
        record = {column: None for column in READ_COLUMNS}
        record.update(
            {
                "id": 4,
                "ts": dt.datetime(2026, 12, 3, 12, 0, tzinfo=dt.timezone.utc),
                "request_id": "r",
                "actor": "u",
                "prompt_tokens": 1,
                "tokens_out": 2,
                "prompt_text": "你好",
                "output_text": "在的",
            }
        )
        conn.results = deque([[tuple(record[c] for c in READ_COLUMNS)]])

        rows = asyncio.run(_collect(backend(conn).iter_rows()))

        assert rows[0]["prompt_text"] == "你好"
        assert rows[0]["output_text"] == "在的"

    def test_after_id_becomes_where_clause(self):
        conn = FakeConn()
        conn.results = deque([[]])

        asyncio.run(_collect(backend(conn).iter_rows(after_id=10)))

        sql, params = conn.log[0]
        assert "id > %s" in sql
        assert params == [10]

    def test_usage_summary_is_aggregated_in_sql(self):
        conn = FakeConn()
        conn.results = deque([(3, 30, 15, 900)])

        got = asyncio.run(backend(conn).aggregate_usage(actor="u"))

        sql = conn.log[0][0]
        assert "COUNT(*)" in sql and "COALESCE(SUM(" in sql
        assert "GROUP BY" not in sql  # 单主体：数据库端一行算完
        assert got == {
            "requests": 3,
            "prompt_tokens": 30,
            "completion_tokens": 15,
            "cost_micros": 900,
        }


async def _collect(gen) -> List[Dict[str, Any]]:
    return [row async for row in gen]
