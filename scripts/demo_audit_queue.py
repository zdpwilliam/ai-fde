#!/usr/bin/env python
"""离线演示：主库宕机 → 账投进队列 → worker 补链 → 验链通过。

为什么离线：要演示「主库写不进去」，得让后端真的抛错；给生产代码开一个
「AUDIT_FORCE_FAIL」开关，比不做这个演示更糟。队列这里用内存替身，
真 Redis 的行为由 `gateway/audit/queue.py` 的契约测试守（XADD / XREADGROUP / XDEL）。
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway.audit import AuditLog, AuditSpool  # noqa: E402

OK, NO, TIP = "  ✅", "  ❌", "  →"


def _load_worker():
    path = ROOT / "scripts" / "audit_worker.py"
    spec = importlib.util.spec_from_file_location("audit_worker_demo", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class FlakyBackend:
    def __init__(self) -> None:
        self.records = []
        self.down = True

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

    async def rows(self):
        return [dict(r) for r in self.records]

    async def find_by_request_id(self, request_id):
        for r in self.records:
            if r.get("request_id") == request_id:
                return dict(r)
        return None


class MemQueue:
    """队列替身：只演示「投进去 → 取出来」，不模拟 Redis 语义。"""

    def __init__(self) -> None:
        self.items = []
        self._seq = 0

    async def publish(self, record):
        self._seq += 1
        self.items.append({"id": f"1-{self._seq}", "record": dict(record)})
        return True

    async def pending(self):
        return len(self.items)

    async def claim(self, *, count, consumer):
        from gateway.audit.queue import QueueMessage

        return [
            QueueMessage(msg_id=item["id"], record=dict(item["record"]))
            for item in self.items[: max(1, count)]
        ]

    async def ack(self, msg_id):
        self.items = [i for i in self.items if i["id"] != msg_id]

    async def close(self):
        return None


async def main() -> int:
    worker = _load_worker()
    tmp = ROOT / "runs" / f"queue-demo-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    spool = AuditSpool(tmp / "spool")
    spool.ensure_ready()
    backend = FlakyBackend()
    queue = MemQueue()
    audit = AuditLog(backend, spool=spool, queue=queue)

    try:
        print("① 主库宕机：三次请求的账进队列（不再直接落本地文件）")
        ids = []
        for i in range(3):
            row = await audit.append(
                actor="tenant-user",
                role="tenant-user",
                action="chat",
                model="awq",
                prompt=f"第 {i + 1} 个问题",
                output="回答",
                request_id=f"demo-queue-{i + 1}",
            )
            ids.append(row["id"])
        print(f"{TIP} 审计号 {ids}（0 = 账还在队列里，尚未入链）")
        print(f"{TIP} 队列待补 {await queue.pending()} 条，本地待补 {await spool.count()} 条")
        if ids != [0, 0, 0] or await spool.count() != 0:
            print(f"{NO} 预期：审计号全 0 且本地文件为空（队列优先于文件）")
            return 1

        print("\n② 主库恢复：worker 把队列里的账补回链上")
        backend.down = False
        stats = await worker.run_round(
            audit, queue, spool, limit=50, file_quota=10, consumer="demo", attempts_limit=3
        )
        print(f"{TIP} 轮次结果 {stats}")
        print(f"{TIP} 队列待补 {await queue.pending()} 条")

        print("\n③ 验链")
        report = await audit.verify_chain()
        rows = await backend.rows()
        print(f"{TIP} ok={report.ok} checked={report.checked} 顺序={[r['request_id'] for r in rows]}")
        if not report.ok or report.checked != 3 or await queue.pending() != 0:
            print(f"{NO} 预期：3 行全部入链、队列清空、链完整")
            return 1

        print("\n结论：主库挂掉时账没有丢——它们先进队列，恢复后由 worker 补回链上。")
        print("       队列也挂的话会退回本地文件（见 demo_audit_spool.py）。")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(asyncio.run(main()))
