"""T2-a: RequestSpec 与四种 profile 的分布契约。

这些测试锁定「压测负载长什么样」，因为后面所有吞吐数字都依赖分布形状。
"""
import statistics

import pytest

from bench.profiles import PROFILES, get_profile
from bench.profiles.base import RequestSpec


class TestRequestSpec:
    def test_rejects_non_positive_prompt(self):
        with pytest.raises(ValueError):
            RequestSpec(prompt_tokens=0, max_tokens=16)

    def test_rejects_non_positive_max_tokens(self):
        with pytest.raises(ValueError):
            RequestSpec(prompt_tokens=16, max_tokens=0)

    def test_shared_prefix_cannot_exceed_prompt(self):
        with pytest.raises(ValueError, match="shared_prefix"):
            RequestSpec(prompt_tokens=100, max_tokens=16, shared_prefix_tokens=200)

    def test_shared_prefix_defaults_to_zero(self):
        assert RequestSpec(prompt_tokens=100, max_tokens=16).shared_prefix_tokens == 0


class TestProfileRegistry:
    def test_four_profiles_registered(self):
        assert set(PROFILES) == {"fixed", "realistic", "prefix_heavy", "mixed"}

    def test_unknown_profile_fails_loudly(self):
        with pytest.raises(KeyError):
            get_profile("does-not-exist")

    @pytest.mark.parametrize("name", ["fixed", "realistic", "prefix_heavy", "mixed"])
    def test_sample_is_deterministic(self, name):
        p = get_profile(name)
        assert p.sample(50, seed=7) == p.sample(50, seed=7)

    @pytest.mark.parametrize("name", ["realistic", "prefix_heavy", "mixed"])
    def test_different_seed_changes_sample(self, name):
        p = get_profile(name)
        assert p.sample(50, seed=1) != p.sample(50, seed=2)

    @pytest.mark.parametrize("name", ["fixed", "realistic", "prefix_heavy", "mixed"])
    def test_all_specs_are_valid(self, name):
        for s in get_profile(name).sample(200, seed=3):
            assert 1 <= s.prompt_tokens <= 8192
            assert 1 <= s.max_tokens <= 4096
            assert 0 <= s.shared_prefix_tokens <= s.prompt_tokens


class TestFixedProfile:
    def test_is_constant(self):
        specs = get_profile("fixed").sample(20, seed=1)
        assert len({(s.prompt_tokens, s.max_tokens) for s in specs}) == 1

    def test_baseline_shape(self):
        s = get_profile("fixed").sample(1, seed=1)[0]
        assert s.prompt_tokens == 1024 and s.max_tokens == 256


class TestRealisticProfile:
    def test_has_long_tail(self):
        """真实负载的 p99 prompt 必须明显大于中位数，否则测不出长尾对 SLA 的冲击。"""
        prompts = [s.prompt_tokens for s in get_profile("realistic").sample(1000, seed=42)]
        p50, p99 = statistics.median(prompts), sorted(prompts)[int(0.99 * len(prompts)) - 1]
        assert p99 > p50 * 1.5

    def test_some_requests_share_system_prompt(self):
        specs = get_profile("realistic").sample(500, seed=42)
        assert 0 < sum(1 for s in specs if s.shared_prefix_tokens > 0) < len(specs)


class TestPrefixHeavyProfile:
    def test_reuse_ratio_is_about_90_percent(self):
        specs = get_profile("prefix_heavy").sample(1000, seed=5)
        ratio = sum(1 for s in specs if s.shared_prefix_tokens > 0) / len(specs)
        assert 0.85 <= ratio <= 0.95

    def test_shared_prefix_is_800_tokens(self):
        specs = [s for s in get_profile("prefix_heavy").sample(200, seed=5) if s.shared_prefix_tokens]
        assert specs and all(s.shared_prefix_tokens == 800 for s in specs)


class TestMixedProfile:
    def test_has_bimodal_tail(self):
        """混合负载：约 10% 请求显著更长，用来打穿 SLA。"""
        prompts = [s.prompt_tokens for s in get_profile("mixed").sample(1000, seed=11)]
        long_ratio = sum(1 for p in prompts if p >= 4096) / len(prompts)
        assert 0.05 <= long_ratio <= 0.20
