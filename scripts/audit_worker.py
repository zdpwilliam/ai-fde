"""审计补链 worker：把「还在外面的账」补回链上。

## 单消费者为什么必须

哈希链的每一行都依赖前一行的 `row_hash`。两个消费者同时算 `prev_hash` 会写出分叉的链——
链还在，但已经不能证明任何东西。所以这个进程**只能跑一个副本**（D106），
横向扩展要先解决链的串行化（显式 Non-Goal）。

## 每轮做什么

1. **先队列**（D121）：队列里是新账，还受 `MAXLEN ~` 裁剪约束——积压越久越可能被裁掉。
2. **再本地文件**，且只取至多 `--file-quota` 条：老账有 `ts` 保真，晚补不影响正确性，
   但不能无限推迟，所以给固定配额防饥饿。
3. 每轮结束清一次超过 7 天的死信，并把被删清单打进日志（D122）。

用法：
    python scripts/audit_worker.py --once
    python scripts/audit_worker.py --interval 5 --limit 200
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gateway.audit.queue import (  # noqa: E402
    DEFAULT_GROUP,
    DEFAULT_MAXLEN,
    DEFAULT_STREAM,
    DEFAULT_TIMEOUT_MS,
    QueueUnavailable,
    RedisStreamQueue,
    create_redis_client,
)
from gateway.audit.spool import AuditSpool  # noqa: E402
from gateway.audit.store import AuditLog, InMemoryAuditBackend  # noqa: E402

log = logging.getLogger("audit.worker")

DEFAULT_FILE_QUOTA = 50
DEFAULT_DEAD_MAX_AGE_SECONDS = 7 * 24 * 3600


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("%s=%r 不是整数，回落默认 %d", name, raw, default)
        return default
    return value if value >= 0 else default


def build_worker(
    *,
    queue_url: str,
    spool_dir: str,
    stream: str = DEFAULT_STREAM,
    maxlen: int = DEFAULT_MAXLEN,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    attempts: int = 5,
    lock_dir: Optional[str] = None,
) -> tuple[AuditLog, RedisStreamQueue, AuditSpool]:
    """把三样东西装好：台账（用于入链）、队列（用于取消息）、待补目录（死信与文件兜底）。"""
    client = create_redis_client(queue_url, timeout_ms=timeout_ms)
    queue = RedisStreamQueue(client, stream=stream, maxlen=maxlen, timeout_ms=timeout_ms)
    spool = AuditSpool(Path(spool_dir), max_attempts=attempts, lock_dir=lock_dir or None)
    spool.ensure_ready()
    # 入链必须打到真正的台账库：配了 PG_DSN 就用 PG，否则才退回内存（演示/单测）。
    dsn = (os.environ.get("PG_DSN") or "").strip()
    backend = InMemoryAuditBackend()
    if dsn:
        from gateway.audit.pg import PgAuditBackend

        backend = PgAuditBackend(
            dsn,
            pool_min=max(1, _env_int("PG_POOL_MIN", 1)),
            pool_max=max(1, _env_int("PG_POOL_MAX", 5)),
            connect_timeout_ms=max(1, _env_int("PG_CONNECT_TIMEOUT_MS", 5000)),
            statement_timeout_ms=max(1, _env_int("PG_STATEMENT_TIMEOUT_MS", 5000)),
        )
    audit = AuditLog(backend, spool=spool)
    return audit, queue, spool


async def drain_queue(
    audit: AuditLog,
    queue: RedisStreamQueue,
    spool: AuditSpool,
    *,
    limit: int,
    consumer: str,
    attempts_limit: int,
) -> Dict[str, int]:
    """消费至多 limit 条消息：成功入链、失败计次重投、达上限转死信。"""
    stats = {"inserted": 0, "duplicate": 0, "retried": 0, "dead": 0}
    messages = await queue.claim(count=limit, consumer=consumer)
    for message in messages:
        record: Dict[str, Any] = dict(message.record)
        attempts = int(record.pop("_attempts", 0))
        if not record:
            # 空载荷 = 坏消息：不能静默丢，也不能无限重试
            spool.write_dead({"msg_id": message.msg_id}, ValueError("载荷为空或不是合法 JSON"), attempts + 1)
            stats["dead"] += 1
            await queue.ack(message.msg_id)
            continue
        try:
            inserted_id = await audit.commit_queued(record)
        except Exception as exc:  # noqa: BLE001 - 入链任何异常都算这次没成
            attempts += 1
            if attempts >= attempts_limit:
                spool.write_dead(record, exc, attempts)
                stats["dead"] += 1
            else:
                record["_attempts"] = attempts
                await queue.publish(record)
                stats["retried"] += 1
            await queue.ack(message.msg_id)
            continue
        if inserted_id is None:
            stats["duplicate"] += 1
        else:
            stats["inserted"] += 1
        await queue.ack(message.msg_id)
    return stats


async def run_round(
    audit: AuditLog,
    queue: Optional[RedisStreamQueue],
    spool: AuditSpool,
    *,
    limit: int,
    file_quota: int,
    consumer: str,
    attempts_limit: int,
    dead_max_age: float = DEFAULT_DEAD_MAX_AGE_SECONDS,
) -> Dict[str, int]:
    """执行一轮：队列 → 文件 → 死信清理。"""
    stats = {"inserted": 0, "duplicate": 0, "retried": 0, "dead": 0, "file_inserted": 0}
    if queue is not None:
        try:
            queued = await drain_queue(
                audit,
                queue,
                spool,
                limit=limit,
                consumer=consumer,
                attempts_limit=attempts_limit,
            )
        except QueueUnavailable:
            log.warning("队列不可用，本轮只处理本地待补", exc_info=True)
        else:
            for key, value in queued.items():
                stats[key] += value

    # 文件侧固定配额：队列再忙，老账也不能被永久推迟（D121）
    if file_quota > 0:
        report = await audit.replay(limit=file_quota)
        stats["file_inserted"] = report.inserted
        stats["dead"] += report.dead

    removed = spool.purge_dead(dead_max_age)
    if removed:
        log.warning("清理超期死信 %d 个：%s", len(removed), ", ".join(removed))
    return stats


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="审计补链 worker（单消费者）")
    parser.add_argument("--once", action="store_true", help="只跑一轮就退出")
    parser.add_argument("--interval", type=float, default=5.0, help="循环间隔秒（默认 5）")
    parser.add_argument("--limit", type=int, default=200, help="每轮从队列取多少条（默认 200）")
    parser.add_argument(
        "--file-quota",
        type=int,
        default=_env_int("AUDIT_QUEUE_FILE_QUOTA", DEFAULT_FILE_QUOTA),
        help=f"每轮从本地待补取多少条（默认 {DEFAULT_FILE_QUOTA}，0 表示不处理文件）",
    )
    parser.add_argument("--consumer", default=f"worker-{os.getpid()}", help="消费者名")
    parser.add_argument("--url", default=os.environ.get("AUDIT_QUEUE_URL", ""), help="Redis URL")
    parser.add_argument(
        "--spool-dir",
        default=os.environ.get("AUDIT_SPOOL_DIR") or str(ROOT / ".spool"),
        help="本地待补目录",
    )
    parser.add_argument(
        "--lock-dir",
        default=os.environ.get("AUDIT_SPOOL_LOCK_DIR") or "",
        help="补录排他锁目录（留空 = 本机临时目录；E21：锁必须留在本地盘）",
    )
    return parser.parse_args(argv)


async def main_async(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    if not args.url:
        print("[BLOCK] 未配置 AUDIT_QUEUE_URL：没有队列就没有可补的账。", file=sys.stderr)
        return 2
    attempts_limit = max(1, _env_int("AUDIT_SPOOL_MAX_ATTEMPTS", 5))
    audit, queue, spool = build_worker(
        queue_url=args.url,
        spool_dir=args.spool_dir,
        stream=os.environ.get("AUDIT_QUEUE_STREAM", DEFAULT_STREAM),
        maxlen=_env_int("AUDIT_QUEUE_MAXLEN", DEFAULT_MAXLEN),
        timeout_ms=_env_int("AUDIT_QUEUE_TIMEOUT_MS", DEFAULT_TIMEOUT_MS),
        attempts=attempts_limit,
        lock_dir=args.lock_dir or None,
    )
    try:
        while True:
            try:
                stats = await run_round(
                    audit,
                    queue,
                    spool,
                    limit=max(1, args.limit),
                    file_quota=args.file_quota,
                    consumer=args.consumer,
                    attempts_limit=attempts_limit,
                )
            except Exception:  # noqa: BLE001 - 单轮失败不该让进程退出
                log.exception("本轮补链失败")
            else:
                print(
                    "轮次结束："
                    f"队列入链 {stats['inserted']}，重复 {stats['duplicate']}，"
                    f"重投 {stats['retried']}，死信 {stats['dead']}，"
                    f"文件入链 {stats['file_inserted']}，待补 {await audit.pending()}"
                )
            if args.once:
                return 0
            await asyncio.sleep(max(0.1, args.interval))
    finally:
        await queue.close()
        backend = getattr(audit._backend, "close", None)
        if backend is not None:
            try:
                await backend()
            except Exception:  # noqa: BLE001 - 关池失败不影响退出
                log.warning("关闭 worker 的 PG 连接池失败", exc_info=True)


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        # Windows 上 psycopg 异步驱动不认 ProactorEventLoop：不切策略的话这一轮
        # 会把队列里的账「重投」一遍（看起来跑过了，其实一行没入库）。
        from gateway.runtime import use_selector_loop_if_windows

        use_selector_loop_if_windows()
        return asyncio.run(main_async(argv))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
