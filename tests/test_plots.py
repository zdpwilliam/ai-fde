"""T7：把压测数字画成图。

图本身对错没法用断言验（没人能断言「这条线好看」），所以这里只钉四件事：
  1. **六张图都出得来**，且是真 PNG（读文件头，不认扩展名）；
  2. **数据缺口不伪装成 0**：缺哪份数据就跳过哪张图并出声，不许画一张空图充数；
  3. **原始数字不进图的前提是解析正确**：summary.csv 里的空串是「该格失败」，不是 0；
  4. **每张图的数据入口都能被单独调用**，免得只能整条流水线一起跑。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from analysis import plots

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _sweep_rows(profile_label: str, qps_values: tuple[float, ...] = (2.0, 4.0, 8.0)) -> list[dict]:
    """一轮 sweep 的行。字段与 `bench/stage.py` 的 `StageResult.as_row()` 对齐。"""
    return [
        {
            "qps": q,
            "sent": int(q * 10),
            "completed": int(q * 10),
            "achieved_qps": q * 0.98,
            "max_in_flight": int(q),
            "tokens_out": int(q * 10) * 21,
            "throughput_tok_s": q * 10 * 21 / 10.0,
            "ttft_p95_ms": 300.0 + q * 10,
            "tpot_p95_ms": 20.0 + q * 2,
            "error_rate": 0.0,
            "passed": True,
            "violations": [],
            "profile": profile_label,
        }
        for q in qps_values
    ]


@pytest.fixture()
def results_dir(tmp_path: Path) -> Path:
    d = tmp_path / "results"
    d.mkdir()
    _write_jsonl(d / "fixed-sweep.jsonl", _sweep_rows("fixed"))
    _write_jsonl(d / "prefix_heavy-sweep.jsonl", _sweep_rows("prefix_heavy"))
    (d / "summary.csv").write_text(
        "\n".join(
            [
                "exp,seqs,btok,sla,qps,throughput_req_s,throughput_tok_s,ttft_p95,tpot_p95,error_rate,passed",
                "E1-1,32,2048,standard,8.0,7.80,163.8,320.0,36.0,0.0,True",
                "E1-1,32,4096,standard,8.0,7.60,159.6,330.0,38.0,0.0,True",
                "E1-1,64,2048,standard,0.0,,,,,,False",
            ]
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    # 网格每格一份 jsonl：探针行（显存）与 final 行都要有，第 6 张图才画得出来
    _write_jsonl(
        d / "E1-1__seqs32__btok2048.jsonl",
        [
            {"probe": True, "exp": "E1-1", "sla": "standard", "seqs": 32, "btok": 2048,
             "gpu_used_mb": 41200, "free_g": 210.0},
            {"final": True, "exp": "E1-1", "seqs": 32, "btok": 2048, "qps": 8.0,
             "throughput_req_s": 7.8, "throughput_tok_s": 163.8, "passed": True},
        ],
    )
    # T8 的复用率对照：复用率越高、同样的 QPS 下 TTFT 越低
    (d / "E1-3__reuse0.9.csv").write_text(
        "qps,ttft_p50_ms,tpot_p95_ms\n2.0,120.0,34.0\n8.0,260.0,40.0\n",
        encoding="utf-8", newline="\n",
    )
    return d


class TestParse:
    def test_float_cell_reads_number_and_tolerates_blank(self) -> None:
        assert plots._parse_float("3.2") == 3.2
        assert plots._parse_float(" 12 ") == 12.0

    def test_float_cell_blank_is_none_not_zero(self) -> None:
        # 空串 = 该格失败 / 没数据。当 0 画进去，图上就变成「延迟为零」的假点。
        for blank in ("", "   ", None):
            assert plots._parse_float(blank) is None

    def test_float_cell_garbage_is_none(self) -> None:
        assert plots._parse_float("nan-ish") is None


class TestSweepLoading:
    def test_profile_label_comes_from_filename(self, results_dir: Path) -> None:
        rows = plots.load_sweep_rows(results_dir)
        assert {r["profile"] for r in rows} == {"fixed", "prefix_heavy"}

    def test_sweep_loading_tolerates_broken_lines(self, tmp_path: Path) -> None:
        d = tmp_path / "r"
        d.mkdir()
        (d / "x-sweep.jsonl").write_text('{"achieved_qps": 1, "tpot_p95_ms": 20}\n{not json\n',
                                         encoding="utf-8", newline="\n")
        rows = plots.load_sweep_rows(d)
        assert len(rows) == 1

    def test_sweep_loading_empty_dir(self, tmp_path: Path) -> None:
        assert plots.load_sweep_rows(tmp_path) == []


class TestSummaryInput:
    def test_failed_cell_stays_none(self, results_dir: Path) -> None:
        rows = plots.load_summary(results_dir / "summary.csv")
        failed = [r for r in rows if r["passed"] is False]
        assert len(failed) == 1
        assert failed[0]["throughput_tok_s"] is None  # 不是 0

    def test_grid_matrix_keeps_holes(self, results_dir: Path) -> None:
        seqs, btok, cells = plots.grid_matrix(plots.load_summary(results_dir / "summary.csv"))
        assert seqs == [32, 64]
        assert btok == [2048, 4096]
        assert cells[(32, 2048)] == pytest.approx(163.8)
        assert cells[(64, 2048)] is None


class TestCostInputs:
    def test_three_curves_decrease_with_throughput(self) -> None:
        curves = plots.cost_curves({10.0, 100.0, 1000.0}, gpu_price_per_hour=15.0)
        assert set(curves) == {"output_only", "in_out", "weighted"}
        for values in curves.values():
            assert values[10.0] > values[100.0] > values[1000.0]

    def test_three_curves_respect_ordering_of_ways(self) -> None:
        # 只算输出最贵、加权居中、in_out 最便宜 —— 这是 E 段三个口径的定义，不是巧合
        curves = plots.cost_curves({100.0}, gpu_price_per_hour=15.0)
        assert curves["output_only"][100.0] > curves["weighted"][100.0] > curves["in_out"][100.0]

    def test_cost_curves_reject_empty(self) -> None:
        with pytest.raises(ValueError, match="at least one"):
            plots.cost_curves(set(), gpu_price_per_hour=15.0)


class TestRender:
    def test_all_six_png_written(self, results_dir: Path, tmp_path: Path) -> None:
        out = tmp_path / "png"
        written = plots.render_all(results_dir=results_dir, out_dir=out)
        assert len(written) == 6, written
        for name, path in written.items():
            data = path.read_bytes()
            assert data.startswith(PNG_MAGIC), name
            assert len(data) > 1000, name

    def test_png_names_are_stable(self, results_dir: Path, tmp_path: Path) -> None:
        written = plots.render_all(results_dir=results_dir, out_dir=tmp_path / "png")
        assert {p.name for p in written.values()} == {
            "01_throughput_vs_latency.png",
            "02_grid_throughput.png",
            "03_cost_three_ways.png",
            "04_mfu_curve.png",
            "05_prefix_reuse.png",
            "06_memory_capacity.png",
        }

    def test_missing_data_is_skipped_not_faked(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        written = plots.render_all(results_dir=empty, out_dir=tmp_path / "png")
        assert written == {}
        err = capsys.readouterr().out
        assert "跳过" in err and "summary.csv" in err

    def test_partial_data_still_draws_what_exists(self, tmp_path: Path) -> None:
        d = tmp_path / "part"
        d.mkdir()
        # 只有网格汇总，没有 sweep / 复用率 / 显存数据
        (d / "summary.csv").write_text(
            "exp,seqs,btok,sla,qps,throughput_req_s,throughput_tok_s,ttft_p95,tpot_p95,error_rate,passed\n"
            "E1-1,32,2048,standard,8.0,7.8,163.8,320.0,36.0,0.0,True\n",
            encoding="utf-8", newline="\n",
        )
        written = plots.render_all(results_dir=d, out_dir=tmp_path / "png")
        assert set(written) == {"grid_throughput", "cost_three_ways", "mfu_curve"}
        assert all(p.exists() for p in written.values())


class TestCli:
    def test_main_returns_zero_when_something_drawn(self, results_dir: Path, tmp_path: Path) -> None:
        rc = plots.main(["--results", str(results_dir), "--out", str(tmp_path / "png")])
        assert rc == 0
        assert len(list((tmp_path / "png").glob("*.png"))) == 6

    def test_main_returns_two_when_nothing_to_draw(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        rc = plots.main(["--results", str(empty), "--out", str(tmp_path / "png")])
        assert rc == 2
