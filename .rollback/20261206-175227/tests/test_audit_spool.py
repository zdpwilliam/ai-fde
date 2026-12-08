"""两级写入与本地待补（E12 / D52–D63）。

这里测的是「审计库挂了会怎样」——不是 mock 文件系统，而是真写 `tmp_path`。
"""

import json
import os
import time

import pytest

from gateway.audit.spool import AuditSpool, SpoolUnavailable
from gateway.audit.store import AuditLog, AuditWriteError, InMemoryAuditBackend

TS = "2026-12-02T10:00:00+00:00"


class FlakyBackend:
    """可切换的主库：down=True 时 last_hash 与 insert 都抛。"""

    def __init__(self) -> None:
        self.records = []
        self.down = True
        self.inserted = 0

    async def last_hash(self) -> str:
        if self.down:
            raise RuntimeError("connect to postgres failed")
        return self.records[-1]["row_hash"] if self.records else "0" * 64

    async def insert(self, row) -> None:
        if self.down:
            raise RuntimeError("connect to postgres failed")
        stored = dict(row)
        stored["id"] = len(self.records) + 1
        self.records.append(stored)
        row["id"] = stored["id"]
        self.inserted += 1

    async def rows(self):
        return [dict(r) for r in self.records]


def make_log(tmp_path, *, backend=None, max_bytes=None, max_attempts=5):
    backend = backend or FlakyBackend()
    spool = AuditSpool(
        tmp_path / ".spool",
        max_bytes=max_bytes if max_bytes is not None else 64 * 1024 * 1024,
        max_attempts=max_attempts,
        lock_stale_seconds=60.0,
        # 锁目录与数据目录分开（E21）：测试里锁落在 tmp_path 下，
        # 免得污染系统临时目录，也让「锁与数据不在一处」可断言。
        lock_dir=tmp_path / ".locks",
    )
    log = AuditLog(backend, full_text=False, now=lambda: TS, spool=spool)
    return log, spool, backend


async def record(log, n=1, action="chat"):
    return await log.append(
        actor=f"u{n}", role="tenant-user", action=action, model="m",
        prompt=f"问题{n}", output=f"答案{n}", tokens_in=3, tokens_out=5,
        filter_verdict="clean", client_ip="127.0.0.1", request_id=f"rid-{n}",
    )


def spool_lines(tmp_path):
    files = sorted((tmp_path / ".spool").glob("audit-*.jsonl"))
    out = []
    for path in files:
        out.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    return out


# ---- 落盘格式 ----

async def test_degraded_write_is_readable_and_carries_facts(tmp_path):
    log, spool, _ = make_log(tmp_path)
    row = await record(log)

    assert row["id"] == 0, "降级时没有主库行号，审计号只能是 0"
    lines = spool_lines(tmp_path)
    assert len(lines) == 1
    line = lines[0]
    assert line["actor"] == "u1" and line["action"] == "chat" and line["ts"] == TS
    assert line["filter_verdict"] == "clean" and line["request_id"] == "rid-1"
    assert "prev_hash" not in line and "row_hash" not in line, "链值是补录时才算的"
    assert line["attempts"] == 0 and line["seq"] == 1


async def test_healthy_backend_never_touches_disk(tmp_path):
    log, spool, backend = make_log(tmp_path)
    backend.down = False

    row = await record(log)

    assert row["id"] == 1
    assert await log.pending() == 0
    assert not (tmp_path / ".spool").exists() or not spool_lines(tmp_path)


async def test_spool_capacity_caps_growth(tmp_path):
    spool = AuditSpool(tmp_path / ".spool", max_bytes=300)
    await spool.write({"actor": "u1", "ts": TS})       # 小记录塞得下

    with pytest.raises(SpoolUnavailable) as excinfo:
        for _ in range(5):
            await spool.write({"actor": "u" * 200, "ts": TS})
    assert "上限" in str(excinfo.value)


async def test_capacity_failure_surfaces_as_audit_error(tmp_path):
    log, spool, _ = make_log(tmp_path, max_bytes=1)

    with pytest.raises(AuditWriteError) as excinfo:
        await record(log)
    assert "待补" in str(excinfo.value), "两级都失败要说清是第二级也不可用"


# ---- 补录 ----

async def test_replay_restores_chain_in_order(tmp_path):
    log, spool, backend = make_log(tmp_path)
    for n in (1, 2, 3):
        await record(log, n)
    assert await log.pending() == 3

    backend.down = False
    report = await log.replay()

    assert report.inserted == 3 and report.failed == 0 and report.dead == 0
    assert report.remaining == 0
    assert [r["actor"] for r in backend.records] == ["u1", "u2", "u3"]
    for prev, row in zip(backend.records, backend.records[1:]):
        assert row["prev_hash"] == prev["row_hash"], "补录后链要逐行接上"
    assert (await log.verify_chain()).ok
    assert await spool.count() == 0


async def test_replay_lands_at_current_tail_but_keeps_event_time(tmp_path):
    log, spool, backend = make_log(tmp_path)
    await record(log, 1)          # 降级：进待补
    backend.down = False
    await record(log, 2)          # 主库恢复后的正常行，先入库

    report = await log.replay()

    assert report.inserted == 1
    assert [r["actor"] for r in backend.records] == ["u2", "u1"], "补录插在链尾，不插队"
    assert backend.records[-1]["ts"] == TS, "但发生时间保真"
    assert (await log.verify_chain()).ok


async def test_replay_failure_keeps_record_and_counts_attempt(tmp_path):
    log, spool, backend = make_log(tmp_path, max_attempts=5)
    await record(log, 1)

    report = await log.replay()   # 主库仍然 down

    assert report.inserted == 0 and report.failed == 1 and report.remaining == 1
    line = spool_lines(tmp_path)[0]
    assert line["attempts"] == 1


async def test_bad_record_goes_to_dead_letter_without_blocking_others(tmp_path):
    log, spool, backend = make_log(tmp_path, max_attempts=2)
    await record(log, 1)
    await record(log, 2)
    backend.down = False

    # 让第一条永远失败：模拟「这一行主库怎么都不收」
    original = log._commit_spooled

    async def commit(rec):
        if rec.get("actor") == "u1":
            raise ValueError("这一行永远进不去")
        return await original(rec)

    first = await spool.replay(commit, limit=None)      # u2 进库，u1 计 1 次失败
    assert first.inserted == 1 and first.failed == 1 and first.dead == 0
    report = await spool.replay(commit, limit=None)     # u1 第 2 次失败 → 达上限转死信

    assert report.dead == 1, "坏行转死信"
    assert report.remaining == 0, "好行已在上一轮补完，队列清空"
    dead_files = list((tmp_path / ".spool" / ".dead").glob("*.jsonl"))
    assert dead_files, "死信目录要有东西"
    dead = json.loads(dead_files[0].read_text(encoding="utf-8").splitlines()[0])
    assert dead["record"]["actor"] == "u1" and "这一行永远进不去" in dead["error"]


# ---- 锁 ----

async def test_concurrent_replay_is_skipped_not_queued(tmp_path):
    log, spool, backend = make_log(tmp_path)
    await record(log, 1)
    backend.down = False
    assert spool._try_lock() is True

    report = await log.replay()

    assert report.skipped is True
    assert backend.inserted == 0, "另一方持锁时不许插库"
    spool._unlock()


async def test_stale_lock_is_taken_over(tmp_path):
    log, spool, backend = make_log(tmp_path)
    await record(log, 1)
    backend.down = False

    spool.ensure_ready()
    lock = spool.lock_path
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("999999 0\n", encoding="utf-8")
    old = time.time() - 3600
    os.utime(lock, (old, old))

    report = await log.replay()

    assert report.skipped is False and report.inserted == 1


# ---- 锁与数据分离（E21）----

async def test_lock_lives_outside_the_data_directory(tmp_path):
    """锁不能落在数据目录里。

    数据目录可能放在共享盘上，而共享盘的 `O_CREAT|O_EXCL` 不保证原子——
    两个补录者会同时「拿到锁」，同一条记录被插两次，链分叉。
    """
    log, spool, backend = make_log(tmp_path)

    assert spool.lock_dir != spool.directory
    assert spool.lock_path.parent == spool.lock_dir
    assert spool.directory not in spool.lock_path.parents

    await record(log, 1)
    backend.down = False
    report = await log.replay()

    assert report.inserted == 1
    assert not (spool.directory / ".replay.lock").exists(), "锁不该写回数据目录"
    assert not spool.lock_path.exists(), "补录结束后锁要释放"


async def test_data_directory_may_live_on_a_shared_path(tmp_path):
    """数据在共享目录、锁在本地目录时，补录照常走通。"""
    shared = tmp_path / "shared" / "spool"
    local = tmp_path / "local-locks"
    spool = AuditSpool(shared, lock_dir=local, lock_stale_seconds=60.0)
    log = AuditLog(FlakyBackend(), full_text=False, now=lambda: TS, spool=spool)

    await record(log, 1)
    log._backend.down = False
    report = await log.replay()

    assert report.inserted == 1
    assert spool.lock_dir == local


async def test_two_spool_instances_on_same_data_share_one_lock(tmp_path):
    """同一待补目录的两个实例必须共用一把锁——锁名由路径派生，与实例无关。"""
    data = tmp_path / ".spool"
    locks = tmp_path / ".locks"
    first = AuditSpool(data, lock_dir=locks)
    second = AuditSpool(data, lock_dir=locks)

    assert first.lock_path == second.lock_path

    assert first._try_lock() is True
    assert second._try_lock() is False, "同一目录的两个实例不能同时拿到锁"
    first._unlock()


async def test_lock_dir_unavailable_skips_replay_instead_of_raising(tmp_path):
    """锁目录拿不到时，本轮跳过而不是抛错——写账路径不受影响。"""
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    spool = AuditSpool(tmp_path / ".spool", lock_dir=blocked / "locks")
    log = AuditLog(FlakyBackend(), full_text=False, now=lambda: TS, spool=spool)

    await record(log, 1)
    log._backend.down = False
    report = await log.replay()

    assert report.skipped is True
    assert report.inserted == 0
    assert "锁" in report.note


async def test_skip_reason_names_the_holder(tmp_path):
    """跳过时要说明是谁挡住的：排障时「被跳过」和「没锁可用」是两回事。"""
    log, spool, backend = make_log(tmp_path)
    await record(log, 1)
    backend.down = False

    assert spool._try_lock() is True
    report = await log.replay()

    assert report.skipped is True
    assert "锁" in report.note
    spool._unlock()


# ---- 计数 ----

async def test_pending_counts_without_side_effects(tmp_path):
    log, spool, _ = make_log(tmp_path)
    await record(log, 1)
    await record(log, 2)

    first = await log.pending()
    second = await log.pending()

    assert first == second == 2
    assert len(spool_lines(tmp_path)) == 2


async def test_without_spool_degraded_write_raises(tmp_path):
    backend = FlakyBackend()
    log = AuditLog(backend, now=lambda: TS)

    with pytest.raises(AuditWriteError):
        await record(log)

    assert await log.pending() == 0


async def test_memory_backend_unaffected_by_spool(tmp_path):
    backend = InMemoryAuditBackend()
    spool = AuditSpool(tmp_path / ".spool")
    log = AuditLog(backend, now=lambda: TS, spool=spool)

    row = await record(log)

    assert row["id"] == 1
    assert await log.pending() == 0
    assert (await log.verify_chain()).ok
