#!/usr/bin/env python
"""离线演示：审计主库宕机 → 落本地待补 → 恢复 → 补录 → 验链。

为什么这个演示不进 HTTP：要演示「主库写不进去」，得让后端真的抛错；
给生产代码开一个「AUDIT_FORCE_FAIL」开关比不做这个演示更糟。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway.audit import AuditLog, AuditSpool  # noqa: E402

OK, NO, TIP = "  ✅", "  ❌", "  →"


class FlakyBackend:
    """可以在「挂」与「好」之间切换的主库。"""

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


async def run(tmp: Path) -> int:
    backend = FlakyBackend()
    spool = AuditSpool(tmp / ".spool")
    log = AuditLog(backend, full_text=False, spool=spool)

    print("① 主库宕机，连续 3 次请求：")
    ids = []
    for n in range(1, 4):
        row = await log.append(
            actor="tenant", role="tenant-user", action="chat", model="qwen",
            prompt=f"问题 {n}", output=f"答案 {n}", tokens_in=5, tokens_out=9,
            filter_verdict="clean", request_id=f"rid-{n}",
        )
        ids.append(row["id"])
    print(f"{TIP} 响应头里的审计号：{ids}（0 表示「账在本地，还没进库」）")
    if ids != [0, 0, 0]:
        print(f"{NO} 降级时审计号应当全是 0")
        return 1

    files = sorted((tmp / ".spool").glob("audit-*.jsonl"))
    pending = await log.pending()
    print(f"{TIP} 待补文件：{[f.name for f in files]}，共 {pending} 条")
    print(f"{TIP} 文件里没有 prev_hash / row_hash —— 主库不可用时取不到链尾，硬算只会写坏链。")
    if pending != 3:
        print(f"{NO} 待补条数应为 3，实际 {pending}")
        return 1

    print("\n② 主库恢复，执行补录：")
    backend.down = False
    report = await log.replay()
    print(f"{TIP} {report.as_string()}")
    if report.inserted != 3 or report.remaining != 0:
        print(f"{NO} 补录未清空队列")
        return 1

    print("\n③ 验链：")
    chain = await log.verify_chain()
    print(f"{TIP} ok={chain.ok} checked={chain.checked} · {chain.message}")
    print(f"{TIP} 补录后的顺序：{[r['actor'] + '#' + str(r['id']) for r in backend.records]}")
    print(f"{TIP} 每行的 ts 仍是事件发生时间——链位由补录时刻决定，时间保真。")
    if not chain.ok:
        print(f"{NO} 补录后链不连续")
        return 1
    if await log.pending() != 0:
        print(f"{NO} 补录后仍有待补")
        return 1

    print("\n 全部符合预期：宕机期间服务照常，账没有丢，恢复后链连续。")
    return 0


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    # 系统临时目录在受限环境里未必可写；用仓内 runs/ 并在结束时清掉
    tmp = ROOT / "runs" / f"spool-demo-{os.getpid()}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        return asyncio.run(run(tmp))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
