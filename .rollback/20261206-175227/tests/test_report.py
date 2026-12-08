"""T7 报告生成器：数据缺失必须明说，判定结果必须可回溯到原始行。

这份渲染器存在的理由很具体——压测跑完会得到几十行 JSONL，而交出去的东西是
一份要被人复核的表格。凡是「表里没有数」的地方，都要能一眼看出是没跑、
还是跑了没过，而不是留一片空白让人猜。
"""
import json

import pytest

from analysis.cost_model import CostInputs
from analysis.report import (
    StageRow,
    build_report,
    cost_table,
    knee,
    knee_table,
    load_rows,
)


def _row(qps, ttft=500.0, tpot=50.0, err=0.0, passed=True, violations=""):
    return {
        "qps": qps,
        "sent": 100,
        "completed": 100,
        "achieved_qps": qps,
        "max_in_flight": 20,
        "ttft_p95_ms": ttft,
        "tpot_p95_ms": tpot,
        "error_rate": err,
        "passed": passed,
        "violations": violations,
    }


def _write(path, rows):
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    return path


def test_load_rows_sorts_by_qps_and_skips_bad_lines(tmp_path):
    p = tmp_path / "stage.jsonl"
    p.write_text(
        "\n".join(
            [
                json.dumps(_row(30)),
                "这不是 JSON",
                json.dumps(_row(10)),
                json.dumps({"kaboom": 1}),
                json.dumps(_row(20)),
                "",
            ]
        ),
        encoding="utf-8",
    )
    rows = load_rows(p)
    assert [r.qps for r in rows] == [10.0, 20.0, 30.0]
    assert all(isinstance(r, StageRow) for r in rows)


def test_load_rows_missing_file_is_empty_not_crash(tmp_path):
    assert load_rows(tmp_path / "never-written.jsonl") == []


def test_load_rows_tolerates_truncated_tail(tmp_path):
    """进程被 kill 时最后一行可能只写了一半，读的时候要跳过而不是抛。"""
    p = tmp_path / "stage.jsonl"
    good = json.dumps(_row(10))
    p.write_text(good + "\n" + '{"qps": 20, "comple', encoding="utf-8")
    rows = load_rows(p)
    assert len(rows) == 1
    assert rows[0].qps == 10.0


def test_knee_takes_last_passing_point():
    rows = [
        StageRow(10, 100, 400, 40, 0.0, True),
        StageRow(20, 100, 600, 55, 0.0, True),
        StageRow(30, 100, 900, 90, 0.0, True),
        StageRow(40, 100, 1800, 150, 0.02, False, "ttft p95 1800 > 1500"),
    ]
    assert knee(rows) == 30.0


def test_knee_all_failed_is_zero_not_first_point():
    rows = [StageRow(10, 100, 2000, 200, 0.5, False, "x")]
    assert knee(rows) == 0.0


def test_knee_table_empty_says_how_to_get_data():
    out = knee_table([])
    assert "bench.sh" in out


def test_knee_table_marks_failed_rows_with_reason():
    rows = [
        StageRow(10, 100, 400, 40, 0.0, True),
        StageRow(20, 100, 1900, 260, 0.03, False, "ttft p95 1900 > 1500"),
    ]
    out = knee_table(rows)
    assert "| 10" in out or "10" in out
    assert "通过" in out
    assert "越界" in out
    assert "ttft p95 1900 > 1500" in out


def test_cost_table_reports_three_bases():
    inputs = CostInputs(gpu_price_per_hour=15.0, tok_s=500.0, ratio_out=0.25)
    out = cost_table(inputs, api_price_per_million=10.0, utilisation=1.0)
    assert "33.33" in out  # output only
    assert "8.33" in out   # in + out
    assert "19.05" in out  # 加权


def test_cost_table_has_breakeven_and_mfu():
    inputs = CostInputs(gpu_price_per_hour=15.0, tok_s=500.0, ratio_out=0.25)
    out = cost_table(inputs, api_price_per_million=10.0, utilisation=1.0)
    assert "416.67" in out
    assert "10.51" in out  # MFU 0.10513


def test_cost_table_scales_with_utilisation():
    inputs = CostInputs(gpu_price_per_hour=15.0, tok_s=500.0, ratio_out=0.25)
    full = cost_table(inputs, api_price_per_million=10.0, utilisation=1.0)
    idle = cost_table(inputs, api_price_per_million=10.0, utilisation=0.5)
    assert "8.33" in full
    assert "16.67" in idle  # 利用率减半，单位成本翻倍


def test_build_report_has_title_and_both_sections():
    rows = [StageRow(10, 100, 400, 40, 0.0, True)]
    inputs = CostInputs(gpu_price_per_hour=15.0, tok_s=500.0, ratio_out=0.25)
    out = build_report(
        stage_rows=rows,
        inputs=inputs,
        api_price_per_million=10.0,
        utilisation=0.8,
        title="32B AWQ 容量与成本",
    )
    assert "# 32B AWQ 容量与成本" in out
    assert "拐点" in out
    assert "单位成本" in out
    assert "10" in out


def test_build_report_without_data_says_so():
    inputs = CostInputs(gpu_price_per_hour=15.0, tok_s=500.0, ratio_out=0.25)
    out = build_report(
        stage_rows=[],
        inputs=inputs,
        api_price_per_million=10.0,
        utilisation=1.0,
        title="空报告",
    )
    assert "bench.sh" in out
    # 没有压测数据时拐点为 0，不能编一个数出来
    assert "0 QPS" in out or "尚未" in out
