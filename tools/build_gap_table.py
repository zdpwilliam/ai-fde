"""把 `等保2.0-差距表.md` 里的表格转成 xlsx。

为什么不手写一份 xlsx：两份就会漂移，而且漂移的永远是没人改的那份（同 T9 的教训）。
Markdown 是源，xlsx 是派生件 —— 这里的解析器就是把「唯一来源」这句话落到实处。

用法：
    .venv/Scripts/python.exe -m tools.build_gap_table
    .venv/Scripts/python.exe -m tools.build_gap_table --out docs/03-compliance/等保2.0-差距表.xlsx
"""
from __future__ import annotations

import argparse
import pathlib
import re
import sys
from dataclasses import dataclass
from typing import List, Optional, Sequence

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

SOURCE = pathlib.Path("docs/03-compliance/等保2.0-差距表.md")
DEFAULT_OUT = pathlib.Path("docs/03-compliance/等保2.0-差距表.xlsx")

SECTION_RE = re.compile(r"^##\s+([A-G])\s*·\s*(.+?)（\d+\s*项.*?）\s*$")
ROW_RE = re.compile(r"^\|\s*([A-G]\d+)\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|\s*(.*?)\s*\|\s*$")

STATUS_MAP = {"✅": "已具备", "⚠️": "部分具备", "❌": "缺失", "—": "不适用"}
HEADERS = ("编号", "领域", "要求（简述）", "本项目现状", "差距与处置", "状态")

# 交付件的视觉口径：白底、深灰表头、细边框；「缺失」整行浅红，让它自己跳出来
HEADER_FILL = PatternFill("solid", fgColor="1F2937")
MISSING_FILL = PatternFill("solid", fgColor="FDE2E2")
PARTIAL_FILL = PatternFill("solid", fgColor="FFF4D6")
THIN = Side(style="thin", color="D1D5DB")


@dataclass(frozen=True)
class GapRow:
    item_id: str
    section: str
    requirement: str
    current: str
    action: str
    status: str


def _status_cell(text: str) -> tuple[str, str]:
    """`⚠️ compose 定义…` → ("部分具备", "compose 定义…")。状态永远挪到独立列，不埋在正文里。"""
    for mark, label in STATUS_MAP.items():
        if text.startswith(mark):
            return label, text[len(mark):].strip()
    return "未标注", text


def parse(markdown: str) -> List[GapRow]:
    rows: List[GapRow] = []
    section: Optional[str] = None
    for line in markdown.splitlines():
        match = SECTION_RE.match(line)
        if match:
            section = f"{match.group(1)} · {match.group(2).strip()}"
            continue
        match = ROW_RE.match(line)
        if not match or section is None:
            continue
        item_id, requirement, current, action = match.groups()
        status, current_body = _status_cell(current)
        rows.append(
            GapRow(
                item_id=item_id,
                section=section,
                requirement=requirement,
                current=current_body,
                action=action,
                status=status,
            )
        )
    return rows


def build(rows: Sequence[GapRow], out_path: pathlib.Path) -> pathlib.Path:
    if not rows:
        raise ValueError("差距表里没有解析到任何条目：先检查 Markdown 的表格格式")

    wb = Workbook()
    sheet = wb.active
    sheet.title = "差距表"

    sheet.append(HEADERS)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF", size=11)
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for row in rows:
        sheet.append((row.item_id, row.section, row.requirement, row.current, row.action, row.status))
        line = sheet.max_row
        fill = MISSING_FILL if row.status == "缺失" else PARTIAL_FILL if row.status == "部分具备" else None
        for cell in sheet[line]:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
            if fill is not None:
                cell.fill = fill
        # 状态列单独上色，方便用筛选器一刀切出「要花钱的」
        state_cell = sheet.cell(row=line, column=6)
        state_cell.alignment = Alignment(horizontal="center", vertical="center")
        state_cell.font = Font(bold=row.status in ("缺失", "部分具备"))

    widths = {"A": 8, "B": 22, "C": 44, "D": 40, "E": 44, "F": 10}
    for column, width in widths.items():
        sheet.column_dimensions[column].width = width
    sheet.row_dimensions[1].height = 28
    sheet.freeze_panes = "A2"

    last = f"F{sheet.max_row}"
    table = Table(displayName="GapTable", ref=f"A1:{last}")
    table.tableStyleInfo = TableStyleInfo(name="TableStyleLight9", showRowStripes=False)
    sheet.add_table(table)

    # 第二页：统计摘要 —— 给评审会看的三个数字，不是给表格读的
    summary = wb.create_sheet("统计")
    summary.append(("状态", "条目数", "占比"))
    for cell in summary[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = HEADER_FILL
        cell.alignment = Alignment(horizontal="center")
    total = len(rows)
    counts = {label: sum(1 for r in rows if r.status == label) for label in STATUS_MAP.values()}
    for label in STATUS_MAP.values():
        count = counts[label]
        summary.append((label, count, f"=IF($B$1=\"\",\"\",{count}/{total})"))
        summary.cell(row=summary.max_row, column=3).number_format = "0.0%"
    summary.append(("合计", total, None))
    summary.column_dimensions["A"].width = 14
    summary.column_dimensions["B"].width = 10
    summary.column_dimensions["C"].width = 12

    # 第三页：按领域分布 —— 「哪一节最缺」比「总共缺多少」更能指导排期
    domain = wb.create_sheet("按领域")
    domain.append(("领域", "缺失", "部分具备", "已具备", "不适用", "合计"))
    for cell in domain[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = HEADER_FILL
        domain.column_dimensions["A"].width = 34
    for column in "BCDEF":
        domain.column_dimensions[column].width = 10
    for section in dict.fromkeys(r.section for r in rows):  # 保持原顺序
        scoped = [r for r in rows if r.section == section]
        domain.append((
            section,
            sum(1 for r in scoped if r.status == "缺失"),
            sum(1 for r in scoped if r.status == "部分具备"),
            sum(1 for r in scoped if r.status == "已具备"),
            sum(1 for r in scoped if r.status == "不适用"),
            len(scoped),
        ))
        domain.cell(row=domain.max_row, column=6).font = Font(bold=True)

    # 说明页：这张表的读法（Markdown 里的那几句告诫必须随文件一起走，否则脱离上下文就变测评报告）
    notes = wb.create_sheet("读法")
    lines = [
        ("这不是测评报告，是排期与预算工具。", True),
        ("「本项目现状」栏写的是练手环境的真实情况，不是理想态；对照生产环境时整列替换。", False),
        ("条款编号刻意省略：等保 2.0 条款号随标准版本与行业细则变化，引错编号比不引更容易在测评现场被抓。", False),
        ("状态口径：已具备 / 部分具备 / 缺失 / 不适用；未标注表示 Markdown 源里漏了标记。", False),
        ("源文件：docs/03-compliance/等保2.0-差距表.md（本文件由 tools/build_gap_table.py 生成，改内容请改源）。", False),
    ]
    for text, bold in lines:
        notes.append((text,))
        cell = notes.cell(row=notes.max_row, column=1)
        cell.font = Font(bold=bold, size=12 if bold else 10)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    notes.column_dimensions["A"].width = 110

    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return out_path


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="差距表 Markdown → xlsx（Markdown 是唯一来源）")
    parser.add_argument("--source", type=pathlib.Path, default=SOURCE)
    parser.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    parser.add_argument("--dry-run", action="store_true", help="只解析并打印统计，不写盘")
    args = parser.parse_args(argv)

    if not args.source.exists():
        print(f"[FATAL] 找不到源文件 {args.source}", file=sys.stderr)
        return 2
    rows = parse(args.source.read_text(encoding="utf-8"))
    if not rows:
        print("[FATAL] 源文件里没有解析到表格条目", file=sys.stderr)
        return 2

    counts = {label: sum(1 for r in rows if r.status == label) for label in STATUS_MAP.values()}
    print(f"解析到 {len(rows)} 项："
          + " / ".join(f"{label} {counts[label]}" for label in STATUS_MAP.values()))
    if len(rows) < 60:
        print(f"[WARN] 只有 {len(rows)} 项，低于规划下限 60", file=sys.stderr)
    if args.dry_run:
        return 0

    path = build(rows, args.out)
    size = path.stat().st_size
    print(f"已写出 {path}（{size} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
