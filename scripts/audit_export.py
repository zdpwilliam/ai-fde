#!/usr/bin/env python
"""CLI 导出：与端点共用同一个导出实现（`gateway.audit.export`）。

为什么要有 CLI：端点要求服务在线且有 admin 令牌；审计员在离线环境里
往往只有数据库访问权，没有网关可用。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gateway.audit.export import build_meta, iter_export_lines_async  # noqa: E402
from gateway.audit.store import AuditLog, InMemoryAuditBackend  # noqa: E402


async def _run(args) -> int:
    from gateway.audit.pg import PgAuditBackend
    from gateway.audit.spool import AuditSpool

    spool_dir = args.dir or os.environ.get("AUDIT_SPOOL_DIR") or "./.spool"
    spool = AuditSpool(spool_dir) if Path(spool_dir).exists() else None
    dsn = (os.environ.get("PG_DSN") or "").strip()
    backend = InMemoryAuditBackend()
    pg = None
    if dsn:
        pg = PgAuditBackend(dsn)
        await pg.start()
        backend = pg
    log = AuditLog(backend, spool=spool)
    out = Path(args.out)
    try:
        # 条数与首尾指纹先查一次，随后边读边写：DB 里十万行也不进内存
        counts = await log.export_meta(since=args.since, until=args.until)
        pending = await log.pending() if spool is not None else 0
        meta = build_meta(
            rows_count=counts["count"],
            first_row_hash=counts["first_row_hash"],
            last_row_hash=counts["last_row_hash"],
            since=args.since,
            until=args.until,
            pending=pending,
        )
    except Exception as exc:  # noqa: BLE001
        if pg is not None:
            await pg.close()
        print(f"[BLOCK] 读取台账失败：{type(exc).__name__}: {exc}")
        return 1
    count = 0
    try:
        with out.open("w", encoding="utf-8", newline="\n") as fh:
            async for line in iter_export_lines_async(
                rows=log.stream_rows(since=args.since, until=args.until), meta=meta
            ):
                fh.write(line + "\n")
                count += 1
    finally:
        if pg is not None:
            await pg.close()
    print(f"[OK] 已导出 {count - 1} 行（含 meta 共 {count} 行）→ {out}")
    print(f"[NOTE] 待补 {pending} 条未导出（它们还没有链值）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="导出台账为 NDJSON")
    ap.add_argument("--out", required=True, help="输出文件路径")
    ap.add_argument("--dir", default=None, help="待补目录（仅用于读 pending 计数）")
    ap.add_argument("--since", type=float, default=None, help="起始时间（epoch 秒，含）")
    ap.add_argument("--until", type=float, default=None, help="结束时间（epoch 秒，不含）")
    args = ap.parse_args()
    if args.since is not None and args.until is not None and args.since >= args.until:
        print("[BLOCK] --since 必须早于 --until")
        return 2
    from gateway.runtime import use_selector_loop_if_windows

    use_selector_loop_if_windows()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
