#!/usr/bin/env python
"""独立验链：只依赖标准库，可整份拷给第三方。

它证明的是「内容未被替换」，不证明「来源可信」——后者需要签名，属另一类问题。

与 `gateway/audit/chain.py` 的关系：**等价实现，不是导入**。一旦 import，
对方就得拷走整个项目才能验，「独立」只剩形式。
两份实现漂移由 `tests/test_audit_export.py` 的等价性测试守着：
改一处必须同步改另一处。

用法：
    python audit_verify.py export.ndjson
    python audit_verify.py part1.ndjson part2.ndjson    # 顺序即接续顺序
    python audit_verify.py export.ndjson --quiet        # 只报结论
"""

from __future__ import annotations

import hashlib
import json
import sys
from typing import Any, Dict, List

GENESIS = "0" * 64
# 与 chain.py 保持一致：id 在算完哈希之后才分配，故不参与；row_hash 自身亦然。
NON_HASHED = (
    "row_hash",
    "id",
    # 计费四列（与 gateway/audit/chain.py 的 BILLING_COLUMNS 必须一致）：
    # 价目可配置，若进哈希则改价即让旧账验不过。
    "cost_micros",
    "price_in_micros",
    "price_out_micros",
    "cost_status",
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def compute_row_hash(prev_hash: str, row: Dict[str, Any]) -> str:
    body = {k: v for k, v in row.items() if k not in NON_HASHED}
    return _sha256(prev_hash + _canonical(body))


def load_file(path: str):
    """返回 (meta, records)。空文件或坏行都显式报错，不做容错猜测。"""
    with open(path, "r", encoding="utf-8") as fh:
        lines = [ln for ln in (line.rstrip("\n") for line in fh) if ln.strip()]
    if not lines:
        raise ValueError("文件为空")
    try:
        meta = json.loads(lines[0])
    except json.JSONDecodeError as exc:
        raise ValueError(f"首行不是合法 JSON：{exc}") from exc
    if not isinstance(meta, dict) or "format_version" not in meta:
        raise ValueError("首行不是 meta（缺 format_version）")
    records = []
    for idx, line in enumerate(lines[1:], start=2):
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"第 {idx} 行不是合法 JSON：{exc}") from exc
    return meta, records


def verify(files: List[str]) -> Dict[str, Any]:
    """逐件、逐行复算；跨件检查接续。返回结论（不抛异常，便于测试）。"""
    checked = 0
    prev_expected = GENESIS
    prev_meta_hash = None
    for path in files:
        try:
            meta, records = load_file(path)
        except (OSError, ValueError) as exc:
            return {"ok": False, "checked": checked, "file": path,
                    "reason": f"读取失败：{exc}"}

        if meta.get("format_version") != 1:
            return {"ok": False, "checked": checked, "file": path,
                    "reason": f"不支持的格式版本 {meta.get('format_version')!r}"}
        if int(meta.get("count") or 0) != len(records):
            return {"ok": False, "checked": checked, "file": path,
                    "reason": f"meta 声称 {meta.get('count')} 条，实际 {len(records)} 条"}
        if records:
            if meta.get("first_row_hash") != records[0].get("row_hash"):
                return {"ok": False, "checked": checked, "file": path,
                        "reason": "首行 row_hash 与 meta 不符"}
            if meta.get("last_row_hash") != records[-1].get("row_hash"):
                return {"ok": False, "checked": checked, "file": path,
                        "reason": "末行 row_hash 与 meta 不符"}
            if prev_meta_hash is not None and records[0].get("prev_hash") != prev_meta_hash:
                return {"ok": False, "checked": checked, "file": path,
                        "reason": "与前一件不接续：本件首行的 prev_hash 不等于前件末行 row_hash"}

        for i, row in enumerate(records, start=1):
            prev_hash = row.get("prev_hash")
            if prev_hash != prev_expected:
                return {"ok": False, "checked": checked, "file": path,
                        "row": i, "id": row.get("id"),
                        "reason": f"prev_hash 断裂（期望 {prev_expected[:12]}…，实际 {str(prev_hash)[:12]}…）"}
            recomputed = compute_row_hash(prev_hash, row)
            if recomputed != row.get("row_hash"):
                return {"ok": False, "checked": checked, "file": path,
                        "row": i, "id": row.get("id"),
                        "reason": f"row_hash 复算不符（期望 {recomputed[:12]}…，实际 {str(row.get('row_hash'))[:12]}…）"}
            prev_expected = recomputed
            checked += 1
        if records:
            prev_meta_hash = meta.get("last_row_hash")

    return {"ok": True, "checked": checked, "pending": None if not files else None}


def main(argv: List[str]) -> int:
    args = [a for a in argv[1:] if not a.startswith("-")]
    quiet = "--quiet" in argv[1:]
    if not args:
        print("用法：audit_verify.py <导出件.ndjson> [更多导出件…] [--quiet]")
        return 2

    result = verify(args)
    if result["ok"]:
        if not quiet:
            print(f"[OK] 验链通过：{result['checked']} 行，链自洽")
            try:
                meta, _ = load_file(args[-1])
                if meta.get("pending"):
                    print(f"[NOTE] 末件 meta 记录 pending={meta['pending']}："
                          "这些账尚未进链，本次校验覆盖不到")
            except (OSError, ValueError):
                pass
        return 0

    where = result.get("file", "")
    pos = ""
    if "row" in result:
        pos = f" 第 {result['row']} 行（id={result.get('id')}）"
    print(f"[BLOCK] 验链失败：{where}{pos} — {result['reason']}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
