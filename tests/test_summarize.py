"""T6 汇总：每格一份 jsonl → 一行 summary.csv（11 列，计划点名）。

为什么汇总要单独测：
    summary.csv 是 T7 出图的唯一输入。列名写错、final 行挑错、空值写成 0，
    图都不会报错 —— 只会画出错的曲线，然后在报告里被当成结论。
    所以这里锁的是「形状」而不是「好不好看」。
"""

import csv
import json
from pathlib import Path

import pytest

from analysis.summarize import (
    SUMMARY_COLUMNS,
    best_cell,
    load_finals,
    main,
    write_summary,
)

COLS = (
    "exp", "seqs", "btok", "sla", "qps", "throughput_req_s", "throughput_tok_s",
    "ttft_p95", "tpot_p95", "error_rate", "passed",
)


def cell_file(results_dir: Path, name: str, rows) -> Path:
    results_dir.mkdir(parents=True, exist_ok=True)
    p = results_dir / name
    p.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    return p


def final_row(seqs=32, btok=2048, *, qps=1.5, passed=True, req=1.4, tok=980.5,
              ttft=900.0, tpot=88.0, err=0.0, sla="standard", exp="E1-1"):
    return {
        "cell": f"seqs={seqs},batched={btok}",
        "seqs": seqs, "btok": btok, "exp": exp, "sla": sla, "profile": "fixed",
        "final": True, "qps": qps, "passed": passed, "error": None,
        "throughput_req_s": req, "throughput_tok_s": tok,
        "ttft_p95": ttft, "tpot_p95": tpot, "error_rate": err,
    }


class TestColumns:
    def test_columns_exactly_as_planned(self):
        assert SUMMARY_COLUMNS == COLS

    def test_header_line_matches(self, tmp_path):
        d = tmp_path / "results"
        cell_file(d, "E1-1__seqs32__btok2048.jsonl", [final_row()])
        out = tmp_path / "summary.csv"
        write_summary(d, out)
        header = out.read_text(encoding="utf-8").splitlines()[0]
        assert header == ",".join(COLS)


class TestSelection:
    def test_only_final_rows_are_used(self, tmp_path):
        d = tmp_path / "results"
        cell_file(d, "a.jsonl", [
            {"seqs": 32, "btok": 2048, "qps": 4.0, "passed": False},
            {"kind": "probe", "free_g": {}, "gpu_used_mb": 1},
            final_row(),
        ])
        finals = load_finals(d)
        assert len(finals) == 1
        assert finals[0]["qps"] == 1.5

    def test_order_is_seqs_then_batched(self, tmp_path):
        d = tmp_path / "results"
        cell_file(d, "z.jsonl", [final_row(seqs=128, btok=2048)])
        cell_file(d, "y.jsonl", [final_row(seqs=32, btok=8192)])
        cell_file(d, "x.jsonl", [final_row(seqs=32, btok=2048)])
        write_summary(d, tmp_path / "summary.csv")
        rows = list(csv.DictReader((tmp_path / "summary.csv").open(encoding="utf-8")))
        assert [(r["seqs"], r["btok"]) for r in rows] == [
            ("32", "2048"), ("32", "8192"), ("128", "2048"),
        ]

    def test_every_cell_file_contributes_one_row(self, tmp_path):
        d = tmp_path / "results"
        for i, btok in enumerate((2048, 4096, 8192)):
            cell_file(d, f"c{i}.jsonl", [final_row(btok=btok)])
        assert write_summary(d, tmp_path / "summary.csv") == 3

    def test_broken_lines_are_skipped_not_fatal(self, tmp_path):
        path = tmp_path / "results"
        path.mkdir()
        (path / "a.jsonl").write_text(
            '{"final": true, "seqs": 8, "btok": 1024, "qps": 1.0}\n{{not json\n',
            encoding="utf-8",
        )
        assert len(load_finals(path)) == 1


class TestHonesty:
    def test_failed_cell_writes_blanks_not_zeros(self, tmp_path):
        d = tmp_path / "results"
        cell_file(d, "a.jsonl", [final_row(passed=False, qps=0.0, req=None, tok=None,
                                           ttft=None, tpot=None)])
        write_summary(d, tmp_path / "summary.csv")
        row = list(csv.DictReader((tmp_path / "summary.csv").open(encoding="utf-8")))[0]
        assert row["passed"] == "False"
        assert row["throughput_req_s"] == ""
        assert row["ttft_p95"] == ""
        assert row["qps"] == "0.0"

    def test_no_data_refuses_to_write_a_cheerful_empty_table(self, tmp_path):
        d = tmp_path / "results"
        d.mkdir()
        out = tmp_path / "summary.csv"
        with pytest.raises(ValueError, match="先跑"):
            write_summary(d, out)
        assert not out.exists(), "空表会让出图环节以为「跑了但全没过」"

    def test_missing_results_dir_names_the_path(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="results"):
            load_finals(tmp_path / "results")

    def test_duplicate_final_rows_for_one_cell_rejected(self, tmp_path):
        """同一格两份 final = 两轮跑进了同一个目录，拐点归谁说不清。"""
        d = tmp_path / "results"
        cell_file(d, "a.jsonl", [final_row(seqs=32, btok=2048)])
        cell_file(d, "b.jsonl", [final_row(seqs=32, btok=2048)])
        with pytest.raises(ValueError, match="重复"):
            write_summary(d, tmp_path / "summary.csv")


class TestCli:
    def test_main_returns_zero_and_writes_file(self, tmp_path, capsys):
        d = tmp_path / "results"
        cell_file(d, "a.jsonl", [final_row()])
        out = tmp_path / "summary.csv"
        assert main(["--results", str(d), "--out", str(out)]) == 0
        assert out.exists()
        assert "1" in capsys.readouterr().out

    def test_main_without_data_exits_two_with_guidance(self, tmp_path, capsys, monkeypatch):
        d = tmp_path / "results"
        d.mkdir()
        assert main(["--results", str(d), "--out", str(tmp_path / "summary.csv")]) == 2
        err = capsys.readouterr().err
        assert "grid" in err.lower()
        assert "summary.csv" in err


class TestBestCell:
    """容量承诺口径：SLA 内吞吐最大的格；同分取更小的 seqs。"""

    def test_only_passed_rows_can_win(self):
        """没通过的格即使吞吐更大，也不能被当成「最优格」写进承诺。"""
        finals = [
            {"seqs": 128, "btok": 2048, "throughput_tok_s": 1200.0, "passed": False},
            {"seqs": 32, "btok": 2048, "throughput_tok_s": 900.0, "passed": True},
        ]
        best = best_cell(finals)
        assert best is not None
        assert best["seqs"] == 32 and best["throughput_tok_s"] == 900.0

    def test_tie_goes_to_smaller_batch(self):
        """吞吐打平时选更小的批：排队更短、尾延迟更稳。"""
        finals = [
            {"seqs": 64, "btok": 4096, "throughput_tok_s": 900.0, "passed": True},
            {"seqs": 32, "btok": 4096, "throughput_tok_s": 900.0, "passed": True},
        ]
        best = best_cell(finals)
        assert best is not None and best["seqs"] == 32

    def test_blank_throughput_is_not_zero(self):
        """空值与脏值不参与比较——把「没跑完」当 0 会让失败格永远赢不了，也说不清。"""
        finals = [
            {"seqs": 32, "btok": 2048, "throughput_tok_s": "", "passed": True},
            {"seqs": 64, "btok": 2048, "throughput_tok_s": "n/a", "passed": True},
            {"seqs": 128, "btok": 2048, "throughput_tok_s": 640.0, "passed": True},
        ]
        best = best_cell(finals)
        assert best is not None and best["seqs"] == 128

    def test_no_pass_returns_none(self):
        finals = [{"seqs": 32, "btok": 2048, "throughput_tok_s": 100.0, "passed": False}]
        assert best_cell(finals) is None
