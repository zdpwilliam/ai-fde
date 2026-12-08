#!/usr/bin/env python
"""待补审计的运维入口：看还剩多少、动手补录（D61）。

用法：
    python scripts/audit_replay.py --status
    python scripts/audit_replay.py --replay --limit 200

`--status` 只读：条数、目录、最早一条的时间、占用字节。
`--replay` 把待补记录按顺序交给主库。

关于 `--replay` 的诚实说明：本仓目前只有内存版主库，补录结果随进程退出消失。
接上 PostgreSQL backend 后，同一条命令就是真补录——命令本身不用改。
"""

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gateway.audit import AuditLog, InMemoryAuditBackend  # noqa: E402
from gateway.audit.spool import AuditSpool  # noqa: E402

DEFAULT_DIR = os.environ.get("AUDIT_SPOOL_DIR", "./.spool")


def _files(spool: AuditSpool):
    return sorted(spool.directory.glob("audit-*.jsonl"))


def status(spool: AuditSpool) -> int:
    files = _files(spool)
    total = 0
    oldest = None
    for path in files:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                total += 1
                if oldest is None:
                    try:
                        oldest = json.loads(line).get("ts")
                    except json.JSONDecodeError:
                        oldest = "(损坏行)"
    print(f"待补目录：{spool.directory}")
    print(f"待补条数：{total}")
    print(f"占用字节：{spool.total_bytes()} / {spool.max_bytes}")
    print(f"最早一条：{oldest or '-'}")
    if total:
        print("\n提示：补录用 --replay；补录前请确认主库可用。")
    return 0


async def replay(spool: AuditSpool, limit) -> int:
    log = AuditLog(InMemoryAuditBackend(), spool=spool)
    report = await log.replay(limit=limit)
    print(report.as_string())
    if report.inserted and isinstance(log._backend, InMemoryAuditBackend):
        print("注意：当前主库是内存实现，补录结果不会持久化；接 PG backend 后此命令即真补录。")
    return 0 if report.dead == 0 else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="审计待补：查看与补录")
    parser.add_argument("--status", action="store_true", help="只读：看还剩多少条")
    parser.add_argument("--replay", action="store_true", help="按顺序补录")
    parser.add_argument("--limit", type=int, default=None, help="本次最多补录多少条")
    parser.add_argument("--dir", default=DEFAULT_DIR, help=f"待补目录（默认 {DEFAULT_DIR}）")
    parser.add_argument(
        "--lock-dir",
        default=os.environ.get("AUDIT_SPOOL_LOCK_DIR") or "",
        help="补录排他锁目录（留空 = 本机临时目录；E21：锁必须留在本地盘）",
    )
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

    spool = AuditSpool(args.dir, lock_dir=args.lock_dir or None)
    if args.replay:
        import asyncio

        from gateway.runtime import use_selector_loop_if_windows

        use_selector_loop_if_windows()

        return asyncio.run(replay(spool, args.limit))
    if args.status:
        return status(spool)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
