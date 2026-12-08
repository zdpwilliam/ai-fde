import pytest

from gateway.main import build_server
from gateway.router.fallback import ModelRouter, RouterPolicy, RouteRequest


class TestThreshold:
    def test_short_prompt_stays_awq(self):
        d = ModelRouter().plan(RouteRequest(tokens_in=1000))
        assert not d.use_bf16
        assert d.endpoint == "awq"

    def test_exactly_at_threshold_stays_awq(self):
        """8192 恰好装得下，不该为它付 BF16 的 2 倍显存。"""
        d = ModelRouter(RouterPolicy(threshold_tokens=8192)).plan(RouteRequest(tokens_in=8192))
        assert not d.use_bf16

    def test_one_token_over_falls_back(self):
        d = ModelRouter(RouterPolicy(threshold_tokens=8192)).plan(RouteRequest(tokens_in=8193))
        assert d.use_bf16
        assert "长上下文" in d.reason
        assert d.endpoint == "bf16"

    def test_custom_threshold(self):
        d = ModelRouter(RouterPolicy(threshold_tokens=4096)).plan(RouteRequest(tokens_in=5000))
        assert d.use_bf16


class TestStructuredOutput:
    def test_json_schema_falls_back(self):
        d = ModelRouter().plan(RouteRequest(tokens_in=100, has_json_schema=True))
        assert d.use_bf16 and "结构化" in d.reason

    def test_tools_falls_back(self):
        d = ModelRouter().plan(RouteRequest(tokens_in=100, has_tools=True))
        assert d.use_bf16 and "tools" in d.reason

    def test_policy_can_allow_structured_on_awq(self):
        """实验对照组：若实测 AWQ 的约束违反率可接受，可关掉这条回退。"""
        router = ModelRouter(RouterPolicy(json_schema_to_bf16=False, tools_to_bf16=False))
        assert not router.plan(RouteRequest(tokens_in=100, has_json_schema=True)).use_bf16

    def test_long_context_wins_over_structured(self):
        """两个条件同时满足时报主因（长上下文），否则日志里看不出真正的瓶颈。"""
        d = ModelRouter().plan(RouteRequest(tokens_in=9999, has_json_schema=True))
        assert "长上下文" in d.reason


class TestValidation:
    def test_negative_tokens_rejected(self):
        with pytest.raises(ValueError, match="tokens_in"):
            RouteRequest(tokens_in=-1)


class TestThresholdFromEnv:
    """决策 B5：阈值来自 FALLBACK_TOKEN_THRESHOLD，不得硬编码（D77）。"""

    def test_env_overrides_default(self, monkeypatch):
        monkeypatch.setenv("FALLBACK_TOKEN_THRESHOLD", "10")
        srv = build_server()
        d = srv.router.plan(RouteRequest(tokens_in=11))
        assert d.use_bf16
        assert "10" in d.reason, "理由要引用实际生效的阈值，而不是写死的 8192"

    def test_non_numeric_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("FALLBACK_TOKEN_THRESHOLD", "abc")
        srv = build_server()
        assert not srv.router.plan(RouteRequest(tokens_in=8192)).use_bf16
        assert srv.router.plan(RouteRequest(tokens_in=8193)).use_bf16

    def test_negative_is_config_error_not_zero_threshold(self, monkeypatch):
        """负数不是「0 阈值」（那会让所有请求都回退），是配置错误。"""
        monkeypatch.setenv("FALLBACK_TOKEN_THRESHOLD", "-5")
        srv = build_server()
        assert not srv.router.plan(RouteRequest(tokens_in=8192)).use_bf16


class TestWeightedSplit:
    """D136–D147：都行的时候按权重分，但规则永远优先。"""

    def _table(self, raw='{"awq": 70, "bf16": 30}'):
        from gateway.router.weights import load_weights

        return load_weights(raw)

    def test_same_sub_always_lands_on_same_endpoint(self):
        from gateway.router.weights import choose_endpoint

        table = self._table()
        picks = {choose_endpoint(table, "tenant-a", allow_bf16=True) for _ in range(20)}
        assert len(picks) == 1

    def test_distribution_is_roughly_the_weights(self):
        """40 个不同主体、70/30：允许 ±20% 的相对偏差，但不许一边倒。"""
        from gateway.router.weights import choose_endpoint

        table = self._table()
        picks = [
            choose_endpoint(table, f"tenant-{i}", allow_bf16=True) for i in range(40)
        ]
        bf16 = picks.count("bf16")
        assert 6 <= bf16 <= 18, bf16

    def test_both_endpoints_appear(self):
        from gateway.router.weights import choose_endpoint

        table = self._table()
        picks = {choose_endpoint(table, f"s{i}", allow_bf16=True) for i in range(40)}
        assert picks == {"awq", "bf16"}

    def test_missing_bf16_collapses_to_awq(self):
        """没配 bf16 地址时，30% 的流量不该变成 30% 的 502。"""
        from gateway.router.weights import choose_endpoint

        table = self._table()
        picks = {
            choose_endpoint(table, f"s{i}", allow_bf16=False) for i in range(40)
        }
        assert picks == {"awq"}

    def test_unconfigured_weights_mean_no_pick(self):
        from gateway.router.weights import choose_endpoint, load_weights

        assert choose_endpoint(load_weights(None), "s", allow_bf16=True) is None
        assert choose_endpoint(load_weights("{}"), "s", allow_bf16=True) is None

    def test_bad_json_falls_back_to_disabled(self):
        from gateway.router.weights import load_weights

        assert not load_weights("{not json").enabled
        assert not load_weights('["awq"]').enabled

    def test_unknown_endpoints_and_bad_values_are_dropped(self):
        from gateway.router.weights import load_weights

        table = load_weights('{"awq": "x", "bf16": 10, "npu": 50, "cfg": -3}')
        assert table.as_dict() == {"bf16": 10}

    def test_zero_total_is_disabled(self):
        from gateway.router.weights import load_weights

        assert not load_weights('{"awq": 0, "bf16": 0}').enabled

    def test_rules_win_over_weights(self):
        """长上下文必须走 bf16：权重不能把它拉回 awq。"""
        d = ModelRouter(RouterPolicy(threshold_tokens=100)).plan(RouteRequest(tokens_in=1000))
        assert d.by_rule
        normal = ModelRouter().plan(RouteRequest(tokens_in=10))
        assert not normal.by_rule
