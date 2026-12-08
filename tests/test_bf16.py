"""T9 BF16 TP=2 对照的测试（台账 B3）。

两类断言：
1. **部署就一处来源**：`deploy/compose.bf16.yml` 是 BF16 容器的唯一定义，主 compose 里不能
   再留一份 —— 两份定义迟早漂移，而漂移的那份一定是没人跑的那份。
2. **对照不编数字**：没有 AWQ 基线时只写 BF16 行并说明缺什么；基线太远就标「仅供参考」。
"""
from __future__ import annotations

import pathlib

import pytest
import yaml

from bench.client.models import RequestResult
from bench.run_bf16 import (
    COLUMNS,
    VARIANT_BF16,
    _parse_args,
    _plan,
    bf16_row,
    compare_with_awq,
    load_baseline,
    main,
    write_bf16_csv,
)
from bench.sla import SLA_TIERS
from bench.stage import run_stage

REPO = pathlib.Path(__file__).resolve().parent.parent
MAIN_COMPOSE = REPO / "deploy" / "docker-compose.yml"
BF16_COMPOSE = REPO / "deploy" / "compose.bf16.yml"


def _compose(path: pathlib.Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ 部署契约
def test_bf16_compose_is_single_source():
    main = _compose(MAIN_COMPOSE)
    assert "vllm-bf16" not in main["services"], "BF16 容器只应在 deploy/compose.bf16.yml 定义"
    # 主 compose 里要留一句指路，否则看代码的人会以为对照被删了
    assert "compose.bf16.yml" in MAIN_COMPOSE.read_text(encoding="utf-8")


def test_bf16_compose_flags_match_decision_b3():
    svc = _compose(BF16_COMPOSE)["services"]["vllm-bf16"]
    cmd = " ".join(str(x) for x in svc["command"])
    assert "--tensor-parallel-size=2" in cmd
    assert "--max-model-len=4096" in cmd          # BF16 单卡装不下 32B 的 KVCache
    assert "--dtype=bfloat16" in cmd
    assert "--model=/models/Qwen2.5-32B-Instruct" in cmd   # 未量化权重
    assert svc["ports"] == ["8001:8000"]
    assert svc["container_name"] == "vllm-bf16"
    assert svc["deploy"]["resources"]["reservations"]["devices"][0]["count"] == 2
    # 不出域（E8）
    assert svc["environment"]["HF_HUB_OFFLINE"] == "1"


def test_bf16_compose_joins_main_project_network():
    """同项目名 → 同默认网络，prometheus 仍能按容器名抓到它，不必改抓取配置。"""
    assert _compose(BF16_COMPOSE)["name"] == _compose(MAIN_COMPOSE)["name"]
    prom = (REPO / "deploy" / "prometheus" / "prometheus.yml").read_text(encoding="utf-8")
    assert "vllm-bf16:8000" in prom


# ------------------------------------------------------------------ 结果形状
def _fake_stage(**over) -> object:
    class _Report:
        tpot_p95_ms = 40.0
        error_rate = 0.0
        passed = True

    class _Stage:
        qps = 8.0
        achieved_qps = 7.5
        ttft_p50_ms = 610.0
        tok_s = 120.0
        report = _Report()

    stage = _Stage()
    for key, value in over.items():
        setattr(stage, key, value)
    return stage


def test_bf16_row_keys_and_rounding():
    row = bf16_row(_fake_stage())
    assert set(row) == set(COLUMNS)
    assert row["variant"] == VARIANT_BF16
    assert row["qps"] == 8.0
    assert row["ttft_p50_ms"] == 610.0
    assert row["tok_s"] == 120.0


def test_write_csv_header_roundtrip(tmp_path):
    path = write_bf16_csv(tmp_path / "E1-4__bf16.csv", [bf16_row(_fake_stage())])
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == ",".join(COLUMNS)
    assert len(lines) == 2
    assert lines[1].split(",")[0] == VARIANT_BF16


def test_load_baseline_skips_bad_lines(tmp_path):
    f = tmp_path / "sweep-standard.jsonl"
    f.write_text(
        '{"qps": 8, "ttft_p50_ms": 300, "tpot_p95_ms": 25, "throughput_tok_s": 400}\n'
        "not json\n"
        "\n"
        '{"qps": 16}\n'
        '{"qps": 16, "ttft_p50_ms": 500, "tpot_p95_ms": 30, "throughput_tok_s": 380}\n',
        encoding="utf-8",
    )
    rows = load_baseline(f)
    assert [r["qps"] for r in rows] == [8, 16]
    assert load_baseline(tmp_path / "nope.jsonl") == []


# -------------------------------------------------------------------- 对照口径
def test_compare_uses_closest_baseline_point():
    bf16 = bf16_row(_fake_stage())
    rows = [
        {"qps": 2, "ttft_p50_ms": 200, "tpot_p95_ms": 20, "throughput_tok_s": 400},
        {"qps": 8, "ttft_p50_ms": 300, "tpot_p95_ms": 25, "throughput_tok_s": 500},
    ]
    cmp = compare_with_awq(bf16, rows)
    assert cmp.baseline_qps == 8
    # BF16 比 AWQ 慢、吞吐低：这才是对照要说的那句「贵多少」
    assert cmp.ttft_ratio == pytest.approx(610 / 300, rel=1e-2)
    assert cmp.tpot_ratio == pytest.approx(40 / 25, rel=1e-2)
    assert cmp.tok_s_ratio == pytest.approx(120 / 500, rel=1e-2)
    assert cmp.passed is True
    assert "同负载对照" in cmp.note


def test_compare_without_baseline_says_what_is_missing():
    cmp = compare_with_awq(bf16_row(_fake_stage()), [])
    assert cmp.baseline_qps is None
    assert cmp.ttft_ratio is None
    assert cmp.passed is False
    assert "基线" in cmp.note and "scripts/bench.sh" in cmp.note


def test_compare_far_baseline_marked_not_conclusive():
    bf16 = bf16_row(_fake_stage(qps=32.0))
    rows = [{"qps": 1, "ttft_p50_ms": 100, "tpot_p95_ms": 10, "throughput_tok_s": 500}]
    cmp = compare_with_awq(bf16, rows)
    assert cmp.passed is False
    assert "仅供参考" in cmp.note
    assert "不作结论" in cmp.note


# ------------------------------------------------------------------------ CLI
def test_dry_run_prints_preconditions(capsys):
    assert main(["--dry-run", "--qps", "8", "--duration", "300"]) == 0
    out = capsys.readouterr().out
    assert "8001" in out
    assert "两张卡空闲" in out
    assert "5 分钟" in out
    assert "E1-4__bf16.csv" in out


def test_defaults_point_at_bf16_instance():
    args = _parse_args([])
    assert args.base_url.endswith(":8001")
    assert args.tier == "standard"
    assert args.model == "Qwen2.5-32B-Instruct"
    assert "E1-4__bf16.csv" in args.out


def test_plan_is_honest_about_scope():
    text = _plan(_parse_args(["--dry-run"]))
    assert "只跑一个 qps 点" in text
    assert "--max-model-len" not in text  # 上下文上界写在 compose 里，这里不重复抄
