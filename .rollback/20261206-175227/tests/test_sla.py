"""T2-b: SLA 判定与阶梯拐点。

判定规则来自决策 C1/C2：三档阈值 + 违约率 <1% 才叫「稳定」。
"""
import pytest

from bench.sla import SLA_TIERS, SLASpec, evaluate, find_knee, percentile


def mk(ttft, tpot, ok=True):
    """构造一条最简请求结果，字段名与 bench.client.models.RequestResult 对齐。"""
    return {"ttft_ms": ttft, "itl_ms": tpot, "ok": ok}


class TestPercentile:
    def test_nearest_rank_p95(self):
        assert percentile(list(range(1, 101)), 95) == 95

    def test_single_value(self):
        assert percentile([7.0], 95) == 7.0

    def test_empty_raises(self):
        with pytest.raises(ValueError):
            percentile([], 95)

    def test_p100_is_max(self):
        assert percentile([3.0, 1.0, 9.0], 100) == 9.0


class TestTiers:
    def test_three_tiers_exist_with_agreed_thresholds(self):
        assert set(SLA_TIERS) == {"interactive", "standard", "batch"}
        assert SLA_TIERS["interactive"] == SLASpec("interactive", 800, 60)
        assert SLA_TIERS["standard"] == SLASpec("standard", 1500, 100)
        assert SLA_TIERS["batch"] == SLASpec("batch", 5000, 200)


class TestEvaluate:
    def test_all_fast_passes(self):
        r = evaluate([mk(100, 20)] * 100, SLA_TIERS["standard"])
        assert r.passed and r.violations == []

    def test_ttft_violation_blocks_pass(self):
        r = evaluate([mk(2000, 20)] * 100, SLA_TIERS["standard"])
        assert not r.passed
        assert any("ttft" in v for v in r.violations)

    def test_tpot_violation_blocks_pass(self):
        r = evaluate([mk(100, 500)] * 100, SLA_TIERS["standard"])
        assert not r.passed
        assert any("tpot" in v for v in r.violations)

    def test_error_rate_above_one_percent_blocks_pass(self):
        results = [mk(100, 20)] * 98 + [mk(0, 0, ok=False)] * 2
        r = evaluate(results, SLA_TIERS["standard"])
        assert not r.passed
        assert any("error_rate" in v for v in r.violations)

    def test_exactly_one_percent_errors_still_passes(self):
        """违约率阈值是 <1%：恰好 1% 不违约，避免把边界写成 <= 的歧义。"""
        results = [mk(100, 20)] * 99 + [mk(0, 0, ok=False)]
        r = evaluate(results, SLA_TIERS["standard"])
        assert r.passed

    def test_failed_requests_do_not_pollute_latency_percentiles(self):
        """失败请求没有 TTFT；若混入 0 会把 p95 拉低，导致假通过。"""
        results = [mk(100, 20)] * 95 + [mk(0, 0, ok=False)] * 5
        r = evaluate(results, SLA_TIERS["standard"])
        assert r.ttft_p95_ms == 100

    def test_empty_results_is_not_pass(self):
        r = evaluate([], SLA_TIERS["standard"])
        assert not r.passed
        assert any("empty" in v for v in r.violations)

    def test_report_keeps_counts(self):
        results = [mk(100, 20)] * 90 + [mk(0, 0, ok=False)] * 10
        r = evaluate(results, SLA_TIERS["standard"])
        assert (r.n, r.n_ok, r.n_err) == (100, 90, 10)
        assert r.error_rate == pytest.approx(0.10)


class TestFindKnee:
    def test_returns_last_passing_qps(self):
        points = [(1, True), (2, True), (4, True), (8, False), (16, False)]
        assert find_knee(points) == 4

    def test_never_passes_returns_zero(self):
        assert find_knee([(1, False), (2, False)]) == 0

    def test_all_pass_returns_max(self):
        assert find_knee([(1, True), (30, True)]) == 30

    def test_non_monotonic_input_takes_last_true_not_first_false(self):
        """实测会抖动：4 qps 掉了但 8 qps 又过，取「最大通过的档位」。"""
        assert find_knee([(2, True), (4, False), (8, True), (16, False)]) == 8

    def test_empty_raises(self):
        with pytest.raises(ValueError):
            find_knee([])
