"""差距表构建器：Markdown 是唯一真值，xlsx 是它的投影。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.build_gap_table import (  # noqa: E402
    HEADERS,
    STATUS_MAP,
    build,
    parse,
)

SOURCE = ROOT / "docs" / "03-compliance" / "等保2.0-差距表.md"


def _sample() -> str:
    return (
        "## A · 安全物理环境（3 项，已具备 1 / 部分 1 / 缺失 1）\n\n"
        "| 编号 | 要求（简述） | 本项目现状 | 差距与处置 |\n"
        "|---|---|---|---|\n"
        "| A1 | 机房出入口 | ✅ 门禁 | 无 |\n"
        "| A2 | 防火 | ⚠️ 有灭火器 | 缺气体灭火 |\n"
        "| A3 | 防水 | ❌ 无 | 需改造 |\n"
        "\n## B · 安全通信网络（1 项，已具备 1）\n\n"
        "| 编号 | 要求（简述） | 本项目现状 | 差距与处置 |\n"
        "|---|---|---|---|\n"
        "| B1 | 通信加密 | ✅ TLS | 无 |\n"
    )


def test_parse_counts_and_statuses() -> None:
    items = parse(_sample())
    assert len(items) == 4
    statuses = [item.status for item in items]
    assert statuses == ["已具备", "部分具备", "缺失", "已具备"]


def test_parse_keeps_section_title() -> None:
    items = parse(_sample())
    assert items[0].section == "A · 安全物理环境"
    assert items[-1].section == "B · 安全通信网络"


def test_parse_unknown_marker_falls_back() -> None:
    items = parse(_sample().replace("✅ 门禁", "门禁"))
    assert items[0].status == "未标注"


def test_parse_drops_broken_rows() -> None:
    items = parse(_sample().replace("| A3 | 防水 | ❌ 无 | 需改造 |", "| A3 | 防水 | 无 |"))
    assert [item.item_id for item in items] == ["A1", "A2", "B1"]


def test_status_map_is_total_for_markers() -> None:
    assert set(STATUS_MAP) == {"✅", "⚠️", "❌", "—"}
    assert STATUS_MAP["❌"] == "缺失"


def test_build_writes_four_sheets(tmp_path: Path) -> None:
    out = tmp_path / "gap.xlsx"
    build(parse(_sample()), out)
    import openpyxl

    wb = openpyxl.load_workbook(out)
    assert wb.sheetnames == ["差距表", "统计", "按领域", "读法"]
    ws = wb["差距表"]
    assert ws.max_row == 1 + 4
    assert tuple(cell.value for cell in ws[1]) == HEADERS
    assert ws.freeze_panes == "A2"


@pytest.mark.skipif(not SOURCE.exists(), reason="差距表源文件不在")
def test_real_source_has_enough_items() -> None:
    items = parse(SOURCE.read_text(encoding="utf-8"))
    assert len(items) >= 60
    assert {item.status for item in items} <= {"已具备", "部分具备", "缺失", "不适用", "未标注"}
