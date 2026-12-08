"""T8 前缀缓存三档对照的测试（台账 C6）。

三个重点：
1. 复用率是唯一变量 —— `ReuseProfile(0.90)` 必须与既有 `PrefixHeavyProfile` 逐条相同，
   否则「复用率变化」这件事被第二个变量污染了。
2. 聚合中位数只能在原始样本上算 —— 拿每格的 P50 再平均一次是错的统计。
3. 验收不达时**不编数字**：返回 passed=False 并解释可能原因，退出码仍是 0（实验结果不是错误）。
"""
from __future__ import annotations

import asyncio

import pytest

from pathlib import Path

from bench.client.models import RequestResult
from bench.profiles.reuse import ReuseProfile
from bench.profiles.specs import PrefixHeavyProfile
from bench.run_prefix import (
    CSV_HEADER,
    ReuseMatrix,
    ReuseRow,
    _parse_ladder,
    _parse_levels,
    _plan,
    _reuse_tag,
    aggregate_p50,
    main,
    reuse_csv_path,
    reuse_gain,
    run_reuse_matrix,
    write_reuse_csv,
)
from bench.sla import SLA_TIERS
from bench.stage import run_stage, ok_ttfts


# --------------------------------------------------------------------- profile
def test_reuse_090_reproduces_prefix_heavy_exactly():
    """reuse=0.9 必须等价于既有的 PrefixHeavyProfile：同 seed 逐条相同。"""
    a = ReuseProfile(0.90).sample(200, seed=7)
    b = PrefixHeavyProfile().sample(200, seed=7)
    assert a == b


def test_reuse_zero_never_shares_prefix():
    specs = ReuseProfile(0.0).sample(50, seed=3)
    assert all(s.shared_prefix_tokens == 0 for s in specs)


def test_reuse_ratio_is_honoured():
    specs = ReuseProfile(0.5).sample(2000, seed=11)
    shared = sum(1 for s in specs if s.shared_prefix_tokens > 0)
    assert 0.45 <= shared / len(specs) <= 0.55


def test_profile_name_carries_the_level():
    assert ReuseProfile(0.5).name == "reuse0.5"
    assert ReuseProfile(0.0).name == "reuse0"


def test_invalid_reuse_rejected():
    for bad in (-0.1, 1.5):
        with pytest.raises(ValueError):
            ReuseProfile(bad)
    with pytest.raises(ValueError):
        ReuseProfile(0.5).sample(0, seed=1)


# ---------------------------------------------------------------- csv plumbing
def test_reuse_csv_path_tags():
    assert reuse_csv_path("r", 0.9).name == "E1-3__reuse0.9.csv"
    assert reuse_csv_path("r", 0.0).name == "E1-3__reuse0.csv"
    assert reuse_csv_path("r", 0.5).name == "E1-3__reuse0.5.csv"
    assert _reuse_tag(0.90) == "0.9"


def _fake_stage(qps: float = 8.0, p50: float = 40.0):
    class _Report:
        tpot_p95_ms = 22.0
        error_rate = 0.0
        passed = True

    class _Stage:
        achieved_qps = qps
        ttft_p50_ms = p50
        report = _Report()

    return _Stage()


def test_write_reuse_csv_header_and_rows(tmp_path):
    rows = [
        ReuseRow(0.0, 1, _fake_stage(1.0, 80.0)),
        ReuseRow(0.0, 2, _fake_stage(1.9, 90.0)),
    ]
    path = write_reuse_csv(tmp_path / "E1-3__reuse0.csv", rows)
    text = path.read_text(encoding="utf-8").splitlines()
    assert text[0] == ",".join(CSV_HEADER)
    assert len(text) == 3
    assert text[1].split(",")[0] == "1.0"      # achieved_qps
    assert text[1].split(",")[1] == "80.0"     # ttft_p50_ms
    assert text[1].split(",")[3] == "0.0"      # reuse


def test_missing_cells_are_not_invented(tmp_path):
    """只跑了 1 格就只写 1 行 —— 补零行会让下游把「没测」画成「延迟为零」。"""
    path = write_reuse_csv(tmp_path / "p.csv", [ReuseRow(0.9, 8, _fake_stage(3.0, 20.0))])
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


# -------------------------------------------------------------------- 聚合口径
def test_aggregate_p50_uses_raw_samples_not_row_p50_average():
    matrix = ReuseMatrix(rows=[], ttfts={0.0: [10.0] * 9 + [1000.0]})
    # 原始样本的 P50 是 10，而「每格 P50 再平均」会得到 (10+1000)/2=505
    assert aggregate_p50(matrix, 0.0) == 10.0


def test_gain_passes_when_reuse_cuts_median_by_more_than_20pct():
    matrix = ReuseMatrix(rows=[], ttfts={0.0: [80.0] * 10, 0.9: [20.0] * 10})
    verdict = reuse_gain(matrix)
    assert verdict.passed is True
    assert verdict.gain == pytest.approx(0.75)
    assert "达到" in verdict.note


def test_gain_fails_with_explanation_not_with_a_guess():
    matrix = ReuseMatrix(rows=[], ttfts={0.0: [80.0] * 10, 0.9: [75.0] * 10})
    verdict = reuse_gain(matrix)
    assert verdict.passed is False
    assert "未达" in verdict.note
    for hint in ("--enable-prefix-caching", "逐字节", "800 token", "并发"):
        assert hint in verdict.note
    # 数字仍是实测的，不是为了让结论好看而调整的
    assert verdict.p50_low_ms == 80.0 and verdict.p50_high_ms == 75.0


def test_gain_without_samples_says_so_instead_of_passing():
    verdict = reuse_gain(ReuseMatrix(rows=[], ttfts={0.0: [], 0.9: []}))
    assert verdict.passed is False
    assert "缺样本" in verdict.note


# ------------------------------------------------------------------ 矩阵装配
class _FakeSend:
    """按 shared_prefix_tokens 模拟缓存命中：命中就省掉 prefill。"""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, spec):
        self.calls += 1
        await asyncio.sleep(0)
        ttft = 20.0 if spec.shared_prefix_tokens else 80.0
        return RequestResult(ttft_ms=ttft, itl_ms=12.0, tokens_out=8, status=200)


async def test_run_reuse_matrix_covers_every_cell():
    matrix = await run_reuse_matrix(
        _FakeSend(),
        sla=SLA_TIERS["batch"],
        profile_factory=ReuseProfile,
        reuse_levels=(0.0, 0.9),
        ladder=(1, 2),
        duration_s=0.2,
        seed=5,
        pool_size=8,
        qps=50.0,
    )
    assert len(matrix.rows) == 4
    assert {row.reuse for row in matrix.rows} == {0.0, 0.9}
    assert {row.concurrency for row in matrix.rows} == {1, 2}
    assert all(row.stage.ttft_p50_ms > 0 for row in matrix.rows)
    assert all(row.stage.report.tpot_p95_ms > 0 for row in matrix.rows)

    verdict = reuse_gain(matrix)
    assert verdict.passed is True
    assert aggregate_p50(matrix, 0.9) < aggregate_p50(matrix, 0.0)


async def test_matrix_rows_for_and_stage_p50_in_row():
    matrix = await run_reuse_matrix(
        _FakeSend(),
        sla=SLA_TIERS["batch"],
        profile_factory=ReuseProfile,
        reuse_levels=(0.5,),
        ladder=(1,),
        duration_s=0.1,
        seed=5,
        pool_size=4,
        qps=100.0,
    )
    assert len(matrix.rows_for(0.5)) == 1
    assert "ttft_p50_ms" in matrix.rows[0].stage.as_row()
    assert ok_ttfts([]) == []


async def test_run_stage_p50_ignores_failed_requests():
    """失败请求 ttft=0，混进中位数会把它拉低；P50 只认成功样本。"""
    calls = {"n": 0}

    async def send(spec):
        calls["n"] += 1
        if calls["n"] % 2 == 0:
            return RequestResult(ttft_ms=0.0, itl_ms=0.0, tokens_out=0, status=500, error="boom")
        return RequestResult(ttft_ms=30.0, itl_ms=10.0, tokens_out=5, status=200)

    stage = await run_stage(send, [object()], SLA_TIERS["batch"], qps=20.0, duration_s=0.2, concurrency=2)
    assert stage.ttft_p50_ms == 30.0


# ------------------------------------------------------------------------- CLI
def test_cli_dry_run_prints_plan_and_spends_nothing(capsys):
    rc = main(["--dry-run", "--reuse", "0,0.5,0.9", "--concurrency", "1,2,4", "--duration", "120"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "9 格" in out
    assert "18 分钟" in out
    assert "E1-3__reuse<R>.csv" in out
    assert "--enable-prefix-caching" in out


def test_plan_states_single_variable_and_single_tenant():
    """下游写报告要照着这段话写口径：只改复用率，且结论不外推到多租户。"""
    text = _plan((0.0, 0.9), (1, 2), 60.0, Path("bench/results"))
    assert "格子数：4 格" in text
    assert "逐字节一致" in text
    assert "单租户" in text


def test_bad_cli_values_rejected():
    with pytest.raises(ValueError):
        _parse_levels("0,2")
    with pytest.raises(ValueError):
        _parse_levels("")
    with pytest.raises(ValueError):
        _parse_ladder("0")
