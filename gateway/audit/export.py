"""审计导出件：NDJSON 生成，端点与 CLI 共用的唯一出口。

为什么这份文件是这个形状：

- 首行是 meta（格式版本、生成时间、过滤回显、条数、首尾指纹、待补条数）。
  一份文件、一次拷贝、一个结论——旁文件在真实交接里必然漏拷。
- 其后每行是**完整**记录，不裁字段。哈希链的输入是整行（除 id/row_hash），
  少一列，对方的复算就断在那一行；脱敏与独立验链互斥，不是偏好问题。
- 只从主库读，不含待补队列（它们还没有链值）。待补条数进 meta，让对方知道
  「还有多少账没进这条链」。
- 导出开始先取快照上界，meta 的条数与末行指纹只覆盖到该边界：meta 在第一行，
  写完再回填首行就等于放弃流式。
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Iterable, Iterator, Optional

__all__ = [
    "FORMAT_VERSION",
    "EXPORT_MEDIA_TYPE",
    "build_meta",
    "record_line",
    "iter_export_lines",
    "iter_export_lines_async",
    "export_to_file",
]

FORMAT_VERSION = 1
EXPORT_MEDIA_TYPE = "application/x-ndjson"


def _dump(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def build_meta(
    *,
    rows: Optional[list] = None,
    rows_count: int = 0,
    first_row_hash: Optional[str] = None,
    last_row_hash: Optional[str] = None,
    since: Optional[float] = None,
    until: Optional[float] = None,
    pending: int = 0,
    generated_at: Optional[float] = None,
) -> Dict[str, Any]:
    """meta 只描述这份文件本身，不描述台账全局。"""
    filt: Dict[str, Any] = {}
    if since is not None:
        filt["since"] = since
    if until is not None:
        filt["until"] = until
    return {
        "format_version": FORMAT_VERSION,
        "generated_at": time.time() if generated_at is None else generated_at,
        "filter": filt,
        "count": int(rows_count),
        "first_row_hash": first_row_hash,
        "last_row_hash": last_row_hash,
        "pending": int(pending),
    }


def record_line(row: Dict[str, Any]) -> str:
    """记录的**唯一**序列化出口：这里不做字段白名单，将来也不许加。"""
    return _dump(row)


def iter_export_lines(
    *,
    rows: Iterable[Dict[str, Any]],
    pending: int = 0,
    since: Optional[float] = None,
    until: Optional[float] = None,
) -> Iterator[str]:
    """逐行产出导出件内容（含首行 meta）。行必须先全部到手，meta 才自洽。"""
    materialised = list(rows)
    meta = build_meta(
        rows_count=len(materialised),
        first_row_hash=str(materialised[0].get("row_hash")) if materialised else None,
        last_row_hash=str(materialised[-1].get("row_hash")) if materialised else None,
        since=since,
        until=until,
        pending=pending,
    )
    yield _dump(meta)
    for row in materialised:
        yield record_line(row)


async def iter_export_lines_async(*, rows, meta: Dict[str, Any]):
    """meta 先算好，随后边读边发：条数与首尾指纹来自一次廉价查询，不必把行攒在内存里。"""
    yield _dump(meta)
    async for row in rows:
        yield record_line(row)


def export_to_file(
    path, *, rows: Iterable[Dict[str, Any]], pending: int = 0,
    since: Optional[float] = None, until: Optional[float] = None,
) -> int:
    """CLI 用：与端点共用 iter_export_lines，避免两条路各写一遍。"""
    count = 0
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for line in iter_export_lines(rows=rows, pending=pending, since=since, until=until):
            fh.write(line + "\n")
            count += 1
    return count
