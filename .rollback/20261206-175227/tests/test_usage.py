# -*- coding: utf-8 -*-
"""用量结算：真值 / 半真 / 全缺 / 脏值 四种输入 × 来源标注。

这一层只负责「判定」，不做换算——换算器在 analysis/cost_model.py，网关不该重复。
"""

import pytest

from gateway.usage import SOURCE_ESTIMATE, SOURCE_UPSTREAM, Settled, settle_usage


class TestUpstreamTruth:
    def test_both_values_from_upstream_are_used(self):
        s = settle_usage(
            {"prompt_tokens": 11, "completion_tokens": 7},
            fallback_in=99,
            fallback_out=99,
        )
        assert (s.prompt_tokens, s.completion_tokens) == (11, 7)
        assert s.source == SOURCE_UPSTREAM

    def test_numeric_strings_are_accepted(self):
        s = settle_usage(
            {"prompt_tokens": "11", "completion_tokens": "7"},
            fallback_in=0,
            fallback_out=0,
        )
        assert s.source == SOURCE_UPSTREAM
        assert s.total_tokens == 18


class TestHalfTruthIsEstimate:
    """只拿到一半时整条标估算：宁可保守，也不让对账人相信一个半真的数。"""

    def test_only_completion_keeps_whole_row_estimate(self):
        s = settle_usage({"completion_tokens": 7}, fallback_in=99, fallback_out=88)
        assert (s.prompt_tokens, s.completion_tokens) == (99, 7)
        assert s.source == SOURCE_ESTIMATE

    def test_only_prompt_keeps_whole_row_estimate(self):
        s = settle_usage({"prompt_tokens": 11}, fallback_in=99, fallback_out=88)
        assert (s.prompt_tokens, s.completion_tokens) == (11, 88)
        assert s.source == SOURCE_ESTIMATE


class TestMissingUsage:
    def test_none_falls_back_to_estimates(self):
        s = settle_usage(None, fallback_in=12, fallback_out=34)
        assert (s.prompt_tokens, s.completion_tokens) == (12, 34)
        assert s.source == SOURCE_ESTIMATE

    def test_empty_usage_falls_back(self):
        s = settle_usage({}, fallback_in=1, fallback_out=2)
        assert s.source == SOURCE_ESTIMATE and s.total_tokens == 3


class TestRejectsMalformed:
    @pytest.mark.parametrize("bad", [-5, True, "abc", 3.5, None])
    def test_bad_values_are_treated_as_missing(self, bad):
        s = settle_usage(
            {"prompt_tokens": bad, "completion_tokens": bad},
            fallback_in=4,
            fallback_out=6,
        )
        assert (s.prompt_tokens, s.completion_tokens) == (4, 6)
        assert s.source == SOURCE_ESTIMATE

    def test_negative_fallbacks_are_clamped(self):
        s = settle_usage(None, fallback_in=-3, fallback_out=-8)
        assert (s.prompt_tokens, s.completion_tokens) == (0, 0)


class TestSettled:
    def test_total_is_sum(self):
        assert Settled(3, 4, SOURCE_UPSTREAM).total_tokens == 7
