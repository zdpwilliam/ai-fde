"""T10: 成本模型（决策 D1 / D2.1 / D3 / D4）。

这一节的每个数字都会被人拿计算器复核，所以测试用**手算值**锁定：
gpu 15 元/卡时、总吞吐 500 tok/s、in:out = 3:1 时的三个口径必须精确到小数。
"""
import pytest

from analysis.cost_model import (
    cost_per_successful_task,
    CostInputs,
    breakeven_tok_s,
    cost_per_million,
    mfu_decode,
    mfu_prefill,
    three_ways,
)


def inputs(**kw):
    base = dict(gpu_price_per_hour=15.0, tok_s=500.0, ratio_out=0.25)
    base.update(kw)
    return CostInputs(**base)


class TestCostPerMillion:
    def test_hand_computed_in_out(self):
        """500 tok/s × 3600 = 1.8M tok/h；15 元 / 1.8M = 8.3333 元/百万。"""
        c = cost_per_million(inputs())
        assert c == pytest.approx(8.3333, rel=1e-4)

    def test_rejects_zero_throughput(self):
        with pytest.raises(ValueError, match="tok_s"):
            cost_per_million(inputs(tok_s=0))

    def test_rejects_negative_price(self):
        with pytest.raises(ValueError, match="gpu_price"):
            cost_per_million(inputs(gpu_price_per_hour=-1))

    def test_cost_falls_as_throughput_rises(self):
        assert cost_per_million(inputs(tok_s=1000)) < cost_per_million(inputs(tok_s=500))


class TestThreeWays:
    def test_output_only_is_strictly_most_expensive(self):
        """输出只占 1/4，分母缩小 4 倍，单价必然最高 —— 这是口径之争的根源。"""
        r = three_ways(inputs())
        assert r["output_only"] == pytest.approx(33.3333, rel=1e-4)
        assert r["output_only"] > r["in_out"]

    def test_in_out_matches_base_cost(self):
        r = three_ways(inputs())
        assert r["in_out"] == pytest.approx(8.3333, rel=1e-4)

    def test_weighted_hand_computed(self):
        """加权：billed = out + 0.25×in。
        I=1.35M/h, O=0.45M/h → billed=0.45+0.3375=0.7875M → 15/0.7875=19.0476。"""
        r = three_ways(inputs())
        assert r["weighted"] == pytest.approx(19.0476, rel=1e-4)

    def test_weighted_lies_between_when_only_in_out_are_reference(self):
        r = three_ways(inputs())
        assert r["in_out"] < r["weighted"] < r["output_only"]

    def test_ratio_out_one_makes_all_equal(self):
        """若输出即全部 token（无 input），三口径必然收敛到同一数字。"""
        r = three_ways(inputs(ratio_out=1.0))
        assert r["output_only"] == pytest.approx(r["in_out"], rel=1e-6)
        assert r["weighted"] == pytest.approx(r["in_out"], rel=1e-6)

    def test_custom_input_weight_changes_weighted_only(self):
        a = three_ways(inputs())
        b = three_ways(inputs(input_weight=0.5))
        assert a["in_out"] == b["in_out"]
        assert b["weighted"] < a["weighted"], "input 权重升高 → 分母变大 → 单价变低"

    def test_rejects_bad_ratio(self):
        with pytest.raises(ValueError, match="ratio_out"):
            three_ways(inputs(ratio_out=0.0))
        with pytest.raises(ValueError, match="ratio_out"):
            three_ways(inputs(ratio_out=1.5))


class TestMFU:
    def test_decode_hand_computed(self):
        """MFU = 2×P×tok_s / peak = 2×32.8e9×500 / 312e12 ≈ 0.10513。"""
        assert mfu_decode(500.0) == pytest.approx(0.10513, rel=1e-3)

    def test_decode_zero_throughput(self):
        assert mfu_decode(0.0) == 0.0

    def test_decode_rejects_negative(self):
        with pytest.raises(ValueError):
            mfu_decode(-1.0)

    def test_prefill_hand_computed(self):
        """32B 在 A100 BF16 peak 312 TFLOPS 上算 4096 token 的 prefill：
        FLOPs = 2×32.8e9×4096 = 2.687e14；耗时 4s → MFU = 2.687e14/(4×312e12) ≈ 0.2153。
        注意这是「能算出来」的耗时下界 = 537 TFLOP / 312 TFLOPS ≈ 1.72s，
        所以实测 prefill MFU 落在 0.2~0.5 才是合理区间，超 1 一定是计时或 token 数记错了。"""
        assert mfu_prefill(4096, 4.0) == pytest.approx(0.2153, rel=1e-3)

    def test_prefill_rejects_impossible_timing(self):
        """计时为 0 或负数必须报错，而不是给出无限大的 MFU。"""
        with pytest.raises(ValueError, match="wall_s"):
            mfu_prefill(4096, 0.0)
        with pytest.raises(ValueError, match="wall_s"):
            mfu_prefill(4096, -1.0)

    def test_decode_mfu_below_one_for_plausible_throughput(self):
        """单卡 500 tok/s 的 MFU 必须在 (0,1) 内；若算出 >1 说明参数量或峰值填错了。"""
        m = mfu_decode(500.0)
        assert 0.0 < m < 1.0

    def test_decode_above_one_flags_impossible(self):
        """1e6 tok/s 单卡不可能 —— 函数如实返回 >1，由调用方判断不合理，不做静默裁剪。"""
        assert mfu_decode(1e6) > 1.0


class TestBreakeven:
    def test_hand_computed(self):
        """15e6/(10×3600)=416.67 tok/s：低于此值不如直接买 API。"""
        be = breakeven_tok_s(gpu_price_per_hour=15.0, api_price_per_million=10.0)
        assert be == pytest.approx(416.6667, rel=1e-3)

    def test_higher_api_price_lowers_breakeven(self):
        a = breakeven_tok_s(15.0, 10.0)
        b = breakeven_tok_s(15.0, 20.0)
        assert b < a, "API 越贵，自建门槛越低"

    def test_expensive_gpu_raises_breakeven(self):
        assert breakeven_tok_s(30.0, 10.0) > breakeven_tok_s(15.0, 10.0)

    def test_rejects_non_positive_api_price(self):
        with pytest.raises(ValueError, match="api_price"):
            breakeven_tok_s(15.0, 0.0)

    def test_verdict_helper(self):
        from analysis.cost_model import breakeven_verdict

        assert "划算" in breakeven_verdict(measured_tok_s=800, gpu_price_per_hour=15, api_price_per_million=10)
        assert "不划算" in breakeven_verdict(measured_tok_s=100, gpu_price_per_hour=15, api_price_per_million=10)


class TestUtilisation:
    def test_utilisation_scales_cost_inversely(self):
        """D3：利用率越低，单位成本越高（同一张卡只卖出部分算力）。"""
        from analysis.cost_model import cost_with_utilisation

        full = cost_with_utilisation(inputs(), utilisation=1.0)
        half = cost_with_utilisation(inputs(), utilisation=0.5)
        assert half == pytest.approx(full * 2, rel=1e-6)

    def test_utilisation_must_be_in_range(self):
        from analysis.cost_model import cost_with_utilisation

        with pytest.raises(ValueError, match="utilisation"):
            cost_with_utilisation(inputs(), utilisation=0.0)
        with pytest.raises(ValueError, match="utilisation"):
            cost_with_utilisation(inputs(), utilisation=1.2)

class TestCostPerSuccessfulTask:
    """台账 C11：元/成功任务是元/百万 token 的派生值，不是第二套口径。"""

    def test_plain_conversion(self) -> None:
        # 60 元/百万 token，一次任务 5 万 token → 3 元
        assert cost_per_successful_task(60.0, 50_000) == pytest.approx(3.0)

    def test_failures_are_paid_for(self) -> None:
        assert cost_per_successful_task(60.0, 50_000, success_rate=0.5) == pytest.approx(6.0)

    def test_rejects_bad_inputs(self) -> None:
        with pytest.raises(ValueError):
            cost_per_successful_task(-1.0, 1000)
        with pytest.raises(ValueError):
            cost_per_successful_task(60.0, 0)
        with pytest.raises(ValueError):
            cost_per_successful_task(60.0, 1000, success_rate=0.0)
