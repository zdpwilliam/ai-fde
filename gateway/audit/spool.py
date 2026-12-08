"""主库不可用时的本地待补台账（决策 E12 / D52–D63）。

设计上只做两件事：**把事实写在本地磁盘上**，以及**按顺序把它们交还主库**。

三个刻意的不做：
1. 不在这里算链值。主库不可用就取不到链尾，硬算只会把链路写坏；
   `prev_hash` 与 `row_hash` 留到补录那一刻现算（D55）。
2. 不记住「发生顺序」去插队。补录一律插到当前链尾，链位由补录时刻决定，
   但记录里的 `ts` 仍是事件发生时间——时序与链位分离，两者都保真。
3. 不自己判「谁在补」。补录权交给外部存储（PG 事务 + advisory lock，
   或 Redis Stream 单消费者）；文件锁只覆盖单机多进程。
   锁与数据分开放（E21）：数据可以在共享盘，锁必须留在本地盘。
"""

import asyncio
import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

__all__ = [
    "AuditSpool",
    "ReplayReport",
    "SpoolUnavailable",
    "DEFAULT_MAX_BYTES",
    "default_lock_dir",
]

DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_LOCK_STALE_SECONDS = 600.0
# 锁目录名的环境变量名：想让锁落在某个固定的本地盘时用它，
# 而不是去改每个调用点的构造参数（脚本与装配期都有构造点）。
LOCK_DIR_ENV = "AUDIT_SPOOL_LOCK_DIR"


def default_lock_dir() -> Path:
    """锁的默认落点：环境变量 > 本机临时目录。

    临时目录在 Linux 上通常是 `/tmp`（tmpfs 或本地盘，原子 `O_EXCL` 有保证），
    在 Windows 上是 `%TEMP%`。两者都不在共享盘上——这正是要的效果。
    临时目录不可写时 `tempfile.gettempdir()` 会退回当前工作目录，
    那同样是本地盘，语义不变，只是锁会落在仓根（已加进 `.gitignore`）。
    """
    configured = (os.environ.get(LOCK_DIR_ENV) or "").strip()
    if configured:
        return Path(configured)
    return Path(tempfile.gettempdir()) / "ai-fde-audit-spool-locks"


class SpoolUnavailable(RuntimeError):
    """待补目录写不进去（不可创建、只读、或已达容量上限）。

    这是「两级都失败」里的第二级失败，调用方必须据此拒绝本次请求（fail-closed）。
    """


@dataclass(slots=True)
class ReplayReport:
    inserted: int = 0
    failed: int = 0
    dead: int = 0
    remaining: int = 0
    skipped: bool = False
    note: str = ""

    def as_string(self) -> str:
        if self.skipped:
            return f"跳过本轮（{self.note}）"
        return (
            f"补录 {self.inserted} 条，失败 {self.failed} 条，"
            f"转死信 {self.dead} 条，仍待补 {self.remaining} 条"
        )


class AuditSpool:
    """本地待补台账。

    目录布局（E21 之后）：

        <directory>/                 待补数据（可以在共享盘上）
            audit-YYYY-MM-DD.jsonl
            .dead/audit-*.jsonl

        <lock_dir>/                  排他锁（默认在本地盘，单独一个目录）
            spool-<hash>.lock

    为什么要把锁分出去：补录需要「同一时刻只有一个补录者」，靠的是
    `O_CREAT|O_EXCL` 的原子性——而这个语义**只有本地文件系统有保证**。
    网络盘（SMB/NFS）上的 `O_EXCL` 可能是「先返回成功再覆盖」，
    于是两个补录者都以为自己拿到了锁，同一条记录被插两次。
    把锁留在本地盘，数据就可以放在共享盘上，两件事互不拖累。
    """

    def __init__(
        self,
        directory: "str | Path",
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        lock_stale_seconds: float = DEFAULT_LOCK_STALE_SECONDS,
        lock_dir: "str | Path | None" = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts 至少为 1；0 会让坏行永远卡在队首")
        self._dir = Path(directory)
        self._dead_dir = self._dir / ".dead"
        self._lock_dir = Path(lock_dir) if lock_dir else default_lock_dir()
        self._lock_path = self._lock_dir / f"{self._lock_key()}.lock"
        self._max_bytes = int(max_bytes)
        self._max_attempts = int(max_attempts)
        self._lock_stale_seconds = float(lock_stale_seconds)
        self._clock = clock or time.time
        self._io_lock = asyncio.Lock()
        self._lock_note = ""

    # ---- 路径与容量 ----
    @property
    def directory(self) -> Path:
        return self._dir

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def lock_dir(self) -> Path:
        """锁目录。与数据目录分开——这是 E21 的核心。"""
        return self._lock_dir

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    def ensure_ready(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        self._dead_dir.mkdir(parents=True, exist_ok=True)
        # 锁目录也一并建好：拿不到锁时本轮跳过，但目录建不出来时要在
        # 装配期就看得见，而不是等到第一次补录才报错。
        try:
            self._lock_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            # 锁目录不可用不阻断写入路径：降级写账与补录是两件事，
            # 写不进去本来就该 fail-closed，补录只是暂时做不了。
            pass

    def _day_path(self, epoch: Optional[float] = None) -> Path:
        stamp = datetime.fromtimestamp(epoch if epoch is not None else self._clock(), tz=timezone.utc)
        return self._dir / f"audit-{stamp.strftime('%Y-%m-%d')}.jsonl"

    def _pending_files(self) -> List[Path]:
        # 文件名带日期，字典序即时间序；这也是「按写入顺序补录」的物理保证
        return sorted(p for p in self._dir.glob("audit-*.jsonl") if p.is_file())

    def total_bytes(self) -> int:
        total = 0
        for path in self._pending_files():
            try:
                total += path.stat().st_size
            except OSError:
                continue
        return total

    async def count(self) -> int:
        """待补条数。只读，不产生副作用——验链接口要反复调它。"""
        await asyncio.sleep(0)  # 让出一次，保持与异步调用方一致
        total = 0
        for path in self._pending_files():
            try:
                with path.open("r", encoding="utf-8") as fh:
                    total += sum(1 for line in fh if line.strip())
            except OSError:
                continue
        return total

    # ---- 写 ----
    async def write(self, record: Dict[str, Any]) -> Dict[str, Any]:
        async with self._io_lock:
            try:
                self.ensure_ready()
            except OSError as exc:
                raise SpoolUnavailable(f"待补目录不可创建：{exc}") from exc
            payload = dict(record)
            payload.setdefault("attempts", 0)
            line = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
            size = len(line.encode("utf-8"))
            if self.total_bytes() + size > self._max_bytes:
                raise SpoolUnavailable(
                    f"待补目录已达容量上限 {self._max_bytes} 字节，拒绝继续降级"
                )
            path = self._day_path()
            payload["seq"] = self._next_seq(path)
            line = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
            try:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError as exc:  # 目录只读 / 磁盘满 / 路径不可写
                raise SpoolUnavailable(f"待补目录写入失败：{exc}") from exc
            return payload

    def _next_seq(self, path: Path) -> int:
        if not path.exists():
            return 1
        try:
            with path.open("r", encoding="utf-8") as fh:
                return sum(1 for line in fh if line.strip()) + 1
        except OSError:
            return 1

    # ---- 锁 ----
    def _lock_key(self) -> str:
        """锁文件名：用待补目录的**绝对路径**做摘要。

        为什么用摘要而不是把路径直接拼进文件名：路径里有分隔符，在 Windows 上
        不能做文件名；路径也可能很长。摘要取前 16 位十六进制足够区分，
        碰撞要凑到同一个待补目录才有意义——而那本来就是同一把锁。
        """
        resolved = str(self._dir.resolve())
        digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
        return f"spool-{digest}"

    def _ensure_lock_dir(self) -> None:
        try:
            self._lock_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SpoolUnavailable(f"锁目录不可创建：{exc}") from exc

    def _try_lock(self) -> bool:
        """拿排他锁。拿不到就把原因记在 `_lock_note` 里，供跳过时说明。"""
        self._lock_note = ""
        try:
            self._ensure_lock_dir()
        except SpoolUnavailable as exc:
            # 锁目录建不出来 = 拿不到排他锁 = 本轮不补录。绝不「没锁也补」：
            # 那正是两条链分叉的开始。
            self._lock_note = f"锁目录不可用：{exc}"
            return False
        for attempt in (0, 1):
            try:
                fd = os.open(self._lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if attempt == 1:
                    self._lock_note = "已有补录者持有锁"
                    return False
                age = time.time() - self._lock_mtime()
                if age < self._lock_stale_seconds:
                    self._lock_note = "已有补录者持有锁"
                    return False
                try:
                    self._lock_path.unlink()
                except OSError as exc:
                    self._lock_note = f"陈旧锁无法接管：{exc}"
                    return False
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()} {self._clock():.0f}\n")
                fh.flush()
                os.fsync(fh.fileno())
            return True
        self._lock_note = "锁状态未知"
        return False

    def _lock_mtime(self) -> float:
        try:
            return self._lock_path.stat().st_mtime
        except OSError:
            return float("-inf")

    def _unlock(self) -> None:
        try:
            self._lock_path.unlink()
        except OSError:
            pass

    # ---- 补录 ----
    async def replay(
        self,
        commit: Callable[[Dict[str, Any]], Awaitable[Optional[int]]],
        *,
        limit: Optional[int] = None,
    ) -> ReplayReport:
        """按写入顺序补录。`commit` 负责「取链尾 → 算链值 → 插入主库」。

        成功后该行从待补文件移除；失败按 `max_attempts` 计次，达上限转死信。
        拿不到锁就跳过本轮，绝不等——等待只会让两个补录者同时活着。
        """
        if not self._try_lock():
            note = self._lock_note or "已有补录者持有锁"
            return ReplayReport(skipped=True, remaining=await self.count(), note=note)
        report = ReplayReport()
        try:
            for path in self._pending_files():
                records = self._read(path)
                if not records:
                    continue
                survivors: List[Dict[str, Any]] = []
                for record in records:
                    if limit is not None and report.inserted >= limit:
                        survivors.append(record)
                        continue
                    try:
                        await commit(dict(record))
                    except Exception as exc:  # noqa: BLE001 - 任何异常都算这一行没成
                        attempts = int(record.get("attempts", 0)) + 1
                        if attempts >= self._max_attempts:
                            self._to_dead(record, attempts, exc)
                            report.dead += 1
                        else:
                            record["attempts"] = attempts
                            survivors.append(record)
                            report.failed += 1
                        continue
                    report.inserted += 1
                self._rewrite(path, survivors)
        finally:
            self._unlock()
        report.remaining = await self.count()
        return report

    def _read(self, path: Path) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        try:
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(json.loads(line))
                    except json.JSONDecodeError:
                        # 半行（写一半断电）——不猜内容，转入死信让人工看
                        out.append({"seq": 0, "ts": "", "attempts": self._max_attempts - 1,
                                    "_raw": line})
        except OSError:
            return []
        return out

    def _rewrite(self, path: Path, records: List[Dict[str, Any]]) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            if not records:
                path.unlink(missing_ok=True)
                tmp.unlink(missing_ok=True)
                return
            with tmp.open("w", encoding="utf-8") as fh:
                for record in records:
                    fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError:
            # 重写失败不能丢原始文件：保留旧文件，报告会把它们算作仍待补
            tmp.unlink(missing_ok=True)

    # ---- 死信：写入与清理（D115 / D122）----
    def write_dead(
        self, record: Dict[str, Any], exc: BaseException, attempts: int = 0
    ) -> Optional[Path]:
        """把一条放弃重试的记录落到 `.dead/`，返回文件路径（写不进去返回 None）。

        队列里的消息没有 `seq`，所以文件名要能自己造一个唯一后缀——
        否则同一天的多条死信会挤进同一个文件，想按条排查就分不清了。
        """
        try:
            self._dead_dir.mkdir(parents=True, exist_ok=True)
            day = datetime.fromtimestamp(self._clock(), tz=timezone.utc).strftime("%Y-%m-%d")
            seq = record.get("seq")
            if seq in (None, ""):
                seq = f"{int(self._clock() * 1000) % 10**9}"
            dead_path = self._dead_dir / f"audit-{day}-{seq}.jsonl"
            while dead_path.exists():
                seq = f"{seq}n"
                dead_path = self._dead_dir / f"audit-{day}-{seq}.jsonl"
            with dead_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(
                    {
                        "record": record,
                        "attempts": attempts,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            return dead_path
        except OSError:
            return None

    def purge_dead(self, max_age_seconds: float = 7 * 24 * 3600) -> List[str]:
        """删除超期死信，返回被删文件名清单（调用方负责记日志，D122）。"""
        if not self._dead_dir.exists():
            return []
        deadline = self._clock() - max_age_seconds
        removed: List[str] = []
        for path in sorted(self._dead_dir.glob("*.jsonl")):
            try:
                if path.stat().st_mtime < deadline:
                    path.unlink()
                    removed.append(path.name)
            except OSError:
                continue
        return removed

    def _to_dead(self, record: Dict[str, Any], attempts: int, exc: BaseException) -> None:
        try:
            self._dead_dir.mkdir(parents=True, exist_ok=True)
            day = datetime.fromtimestamp(self._clock(), tz=timezone.utc).strftime("%Y-%m-%d")
            dead_path = self._dead_dir / f"audit-{day}-{record.get('seq', 0)}.jsonl"
            with dead_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(
                    {"record": record, "attempts": attempts, "error": f"{type(exc).__name__}: {exc}"},
                    ensure_ascii=False, sort_keys=True,
                ) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            pass
