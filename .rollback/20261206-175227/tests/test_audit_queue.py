"""投递队列与三级降级（组 1）。

这一层的行为面很窄但每条都关键：账最后落在哪一级、响应头里的审计号是不是 0、
以及「三级都失败」时请求是否真的被拒。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pytest

from gateway.audit import queue as queue_mod
from gateway.audit.queue import QueueMessage, QueueUnavailable
from gateway.audit.spool import AuditSpool
from gateway.audit.store import AuditLog, AuditWriteError, InMemoryAuditBackend


class FakeQueue:
    """内存队列：用来观察「投了什么、还欠几条」。"""

    def __init__(self) -> None:
        self.messages: List[Dict[str, Any]] = []
        self.down = False
        self.closed = False
        self._seq = 0
        self._acked: List[str] = []

    async def publish(self, record: Dict[str, Any]) -> bool:
        if self.down:
            raise QueueUnavailable("fake queue down")
        self._seq += 1
        self.messages.append({"id": f"1-{self._seq}", "record": dict(record)})
        return True

    async def pending(self) -> int:
        if self.down:
            raise QueueUnavailable("fake queue down")
        return len(self.messages)

    async def claim(self, *, count: int, consumer: str) -> List[QueueMessage]:
        if self.down:
            raise QueueUnavailable("fake queue down")
        out = []
        for item in self.messages[: max(1, count)]:
            out.append(QueueMessage(msg_id=item["id"], record=dict(item["record"])))
        return out

    async def ack(self, msg_id: str) -> None:
        if self.down:
            raise QueueUnavailable("fake queue down")
        self._acked.append(msg_id)
        self.messages = [m for m in self.messages if m["id"] != msg_id]

    async def close(self) -> None:
        self.closed = True

    # --- 测试辅助 ---
    @property
    def acked(self) -> List[str]:
        return list(self._acked)


class DeadBackend(InMemoryAuditBackend):
    """主库整体不可用：`last_hash` 与 `insert` 都炸。"""

    def __init__(self) -> None:
        super().__init__()
        self.down = True

    async def last_hash(self) -> str:
        if self.down:
            raise OSError("connect to postgres failed")
        return await super().last_hash()

    async def insert(self, row: Dict[str, Any]) -> None:
        if self.down:
            raise OSError("connect to postgres failed")
        await super().insert(row)


async def _append(log: AuditLog, *, request_id: str = "req-1", prompt: str = "你好") -> Dict[str, Any]:
    return await log.append(
        actor="tenant-user",
        role="tenant-user",
        action="chat",
        model="awq",
        prompt=prompt,
        output="回答",
        request_id=request_id,
    )


class TestThreeTier:
    async def test_backend_failure_lands_in_queue(self) -> None:
        q = FakeQueue()
        log = AuditLog(DeadBackend(), queue=q)

        row = await _append(log)

        assert row["id"] == 0
        assert len(q.messages) == 1
        assert q.messages[0]["record"]["request_id"] == "req-1"

    async def test_queue_failure_falls_back_to_spool(self, tmp_path) -> None:
        q = FakeQueue()
        q.down = True
        log = AuditLog(DeadBackend(), queue=q, spool=AuditSpool(tmp_path / "spool"))

        row = await _append(log)

        assert row["id"] == 0
        files = list((tmp_path / "spool").glob("audit-*.jsonl"))
        assert len(files) == 1
        assert json.loads(files[0].read_text(encoding="utf-8").strip())["request_id"] == "req-1"

    async def test_all_three_fail_raises(self, tmp_path) -> None:
        q = FakeQueue()
        q.down = True
        blocker = tmp_path / "blocked"
        blocker.write_text("not a directory", encoding="utf-8")
        log = AuditLog(DeadBackend(), queue=q, spool=AuditSpool(blocker))

        with pytest.raises(AuditWriteError):
            await _append(log)

    async def test_no_queue_keeps_two_tiers(self, tmp_path) -> None:
        log = AuditLog(DeadBackend(), spool=AuditSpool(tmp_path / "spool"))

        row = await _append(log)

        assert row["id"] == 0
        assert list((tmp_path / "spool").glob("audit-*.jsonl"))

    async def test_healthy_backend_uses_no_queue(self) -> None:
        q = FakeQueue()
        backend = InMemoryAuditBackend()
        log = AuditLog(backend, queue=q)

        row = await _append(log)

        assert row["id"] == 1
        assert q.messages == []


class TestPayloadShape:
    async def test_payload_carries_business_facts(self) -> None:
        q = FakeQueue()
        log = AuditLog(DeadBackend(), queue=q, full_text=True)

        await _append(log, prompt="制造炸弹")

        record = q.messages[0]["record"]
        assert record["prompt_text"] == "制造炸弹"
        assert record["output_text"] == "回答"
        assert record["prompt_sha256"]
        assert record["tokens_source"] == "estimate"

    async def test_payload_has_no_chain_values(self) -> None:
        q = FakeQueue()
        log = AuditLog(DeadBackend(), queue=q)

        await _append(log)

        record = q.messages[0]["record"]
        for key in ("prev_hash", "row_hash", "id", "seq", "attempts"):
            assert key not in record, f"待补记录不该带 {key}"


class TestPending:
    async def test_pending_sums_local_and_queued(self, tmp_path) -> None:
        q = FakeQueue()
        q.down = True
        log = AuditLog(DeadBackend(), queue=q, spool=AuditSpool(tmp_path / "spool"))
        for i in range(2):
            await _append(log, request_id=f"local-{i}")
        q.down = False
        q.messages = [{"id": f"1-{i}", "record": {}} for i in range(5)]

        assert await log.pending() == 7

    async def test_pending_survives_queue_outage(self, tmp_path) -> None:
        q = FakeQueue()
        q.down = True
        log = AuditLog(DeadBackend(), queue=q, spool=AuditSpool(tmp_path / "spool"))
        await _append(log)

        assert await log.pending() == 1

    async def test_pending_zero_without_any_side_container(self) -> None:
        log = AuditLog(InMemoryAuditBackend())

        assert await log.pending() == 0


class TestRedisStreamQueueContract:
    """真实实现对 client 的调用形状——不需要真的 Redis。"""

    async def test_publish_uses_xadd_with_approximate_trim(self) -> None:
        calls: List[tuple] = []

        class Client:
            async def xadd(self, stream, fields, **kwargs):
                calls.append((stream, fields, kwargs))
                return "1-1"

        q = queue_mod.RedisStreamQueue(Client(), maxlen=1000)
        await q.publish({"request_id": "r1"})

        stream, fields, kwargs = calls[0]
        assert stream == queue_mod.DEFAULT_STREAM
        assert json.loads(fields["payload"]) == {"request_id": "r1"}
        assert kwargs == {"maxlen": 1000, "approximate": True}

    async def test_publish_failure_raises_queue_unavailable(self) -> None:
        class Client:
            async def xadd(self, *a, **kw):
                raise ConnectionError("boom")

        with pytest.raises(QueueUnavailable):
            await queue_mod.RedisStreamQueue(Client()).publish({})

    async def test_ack_deletes_so_xlen_means_backlog(self) -> None:
        seen: List[tuple] = []

        class Client:
            async def xack(self, stream, group, msg_id):
                seen.append(("xack", msg_id))

            async def xdel(self, stream, msg_id):
                seen.append(("xdel", msg_id))

            async def xlen(self, stream):
                return 3

        q = queue_mod.RedisStreamQueue(Client())
        await q.ack("7-1")

        assert seen == [("xack", "7-1"), ("xdel", "7-1")]
        assert await q.pending() == 3

    async def test_claim_parses_payload_and_keeps_bad_rows(self) -> None:
        class Client:
            async def xgroup_create(self, *a, **kw):
                raise RuntimeError("BUSYGROUP consumer group already exists")

            async def xreadgroup(self, group, consumer, streams, count=None):
                return [
                    [
                        "audit:pending",
                        [
                            ("1-1", {"payload": json.dumps({"request_id": "a"})}),
                            ("1-2", {"payload": "{not json"}),
                            ("1-3", {}),
                        ],
                    ]
                ]

        q = queue_mod.RedisStreamQueue(Client())
        got = await q.claim(count=10, consumer="worker-1")

        assert [m.msg_id for m in got] == ["1-1", "1-2", "1-3"]
        assert got[0].record == {"request_id": "a"}
        # 坏载荷不做静默丢弃：留空 record 交给 worker 判失败、计次、转死信
        assert got[1].record == {}
        assert got[2].record == {}

    async def test_pending_failure_is_explicit(self) -> None:
        class Client:
            async def xlen(self, stream):
                raise ConnectionError("boom")

        with pytest.raises(QueueUnavailable):
            await queue_mod.RedisStreamQueue(Client()).pending()


# ===== 组 2：worker 的取用顺序、幂等与死信 =====

import importlib.util
import os
from pathlib import Path

WORKER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "audit_worker.py"


def _load_worker():
    spec = importlib.util.spec_from_file_location("audit_worker_mod", WORKER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


worker = _load_worker()


class PickyBackend(InMemoryAuditBackend):
    """对指定 request_id 永远插入失败，用来制造「同一条账反复入不了链」。"""

    def __init__(self, bad_ids=()) -> None:
        super().__init__()
        self.bad = set(bad_ids)

    async def insert(self, row: Dict[str, Any]) -> None:
        if row.get("request_id") in self.bad:
            raise OSError("insert refused")
        await super().insert(row)


def _record(request_id: str, prompt: str = "你好") -> Dict[str, Any]:
    return {
        "ts": "2026-12-02T10:00:00+00:00",
        "request_id": request_id,
        "actor": "tenant-user",
        "role": "tenant-user",
        "action": "chat",
        "model": "awq",
        "prompt_tokens": 2,
        "tokens_out": 3,
        "tokens_source": "estimate",
        "prompt_sha256": "x" * 64,
        "prompt_excerpt": prompt,
        "output_sha256": "y" * 64,
        "filter_verdict": "clean",
        "status": 200,
        "client_ip": "127.0.0.1",
    }


class TestWorker:
    async def test_consumes_in_queue_order(self, tmp_path) -> None:
        backend = InMemoryAuditBackend()
        spool = AuditSpool(tmp_path / "spool")
        spool.ensure_ready()
        log = AuditLog(backend, spool=spool)
        q = FakeQueue()
        for rid in ("A", "B", "C"):
            await q.publish(_record(rid))

        stats = await worker.run_round(
            log, q, spool, limit=10, file_quota=0, consumer="w1", attempts_limit=3
        )

        assert stats["inserted"] == 3
        stored = await backend.rows()
        assert [r["request_id"] for r in stored] == ["A", "B", "C"]
        for prev, cur in zip(stored, stored[1:]):
            assert cur["prev_hash"] == prev["row_hash"]
        assert q.acked == ["1-1", "1-2", "1-3"]

    async def test_duplicate_delivery_does_not_double_insert(self, tmp_path) -> None:
        backend = InMemoryAuditBackend()
        spool = AuditSpool(tmp_path / "spool")
        spool.ensure_ready()
        log = AuditLog(backend, spool=spool)
        q = FakeQueue()
        await q.publish(_record("dup"))
        await q.publish(_record("dup"))

        stats = await worker.run_round(
            log, q, spool, limit=10, file_quota=0, consumer="w1", attempts_limit=3
        )

        assert stats["inserted"] == 1
        assert stats["duplicate"] == 1
        assert len(await backend.rows()) == 1

    async def test_bad_message_goes_to_dead_letter_without_blocking(self, tmp_path) -> None:
        backend = PickyBackend(bad_ids={"bad"})
        spool = AuditSpool(tmp_path / "spool")
        spool.ensure_ready()
        log = AuditLog(backend, spool=spool)
        q = FakeQueue()
        await q.publish(_record("bad"))
        await q.publish(_record("good"))

        await worker.run_round(
            log, q, spool, limit=10, file_quota=0, consumer="w1", attempts_limit=2
        )
        # 第一轮：bad 计次 1 后重投，good 正常入链
        assert [r["request_id"] for r in await backend.rows()] == ["good"]

        await worker.run_round(
            log, q, spool, limit=10, file_quota=0, consumer="w1", attempts_limit=2
        )
        # 第二轮：bad 达上限，进死信并从队列确认
        dead_files = list((tmp_path / "spool" / ".dead").glob("*.jsonl"))
        assert len(dead_files) == 1
        assert "insert refused" in dead_files[0].read_text(encoding="utf-8")
        assert q.messages == []

    async def test_file_quota_limits_local_phase(self, tmp_path) -> None:
        backend = InMemoryAuditBackend()
        spool = AuditSpool(tmp_path / "spool")
        spool.ensure_ready()
        log = AuditLog(backend, spool=spool)
        for i in range(5):
            await spool.write(_record(f"file-{i}"))

        await worker.run_round(
            log, None, spool, limit=10, file_quota=2, consumer="w1", attempts_limit=3
        )
        assert len(await backend.rows()) == 2

        await worker.run_round(
            log, None, spool, limit=10, file_quota=2, consumer="w1", attempts_limit=3
        )
        assert len(await backend.rows()) == 4

    async def test_purges_only_expired_dead_letters(self, tmp_path) -> None:
        spool = AuditSpool(tmp_path / "spool")
        spool.ensure_ready()
        old = spool.write_dead(_record("old"), OSError("boom"), 5)
        fresh = spool.write_dead(_record("fresh"), OSError("boom"), 5)
        assert old is not None and fresh is not None
        stale = __import__("time").time() - 8 * 24 * 3600
        os.utime(old, (stale, stale))

        removed = spool.purge_dead()

        assert removed == [old.name]
        assert fresh.exists() and not old.exists()
