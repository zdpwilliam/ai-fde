"""前缀复用率可调的 profile：T8 的单一变量。

T8 要回答的问题是「同一段 800 token system prompt 有 x% 请求共用时，TTFT 能降多少」，
所以它必须只改「多少请求带共享前缀」这一个变量：prompt 长度分布、output 长度分布、
并发阶梯、SLA 档位全部固定。`PrefixHeavyProfile` 把 0.90 写死成了常量，
本模块把它变成参数，并保留与之一致的分布形状。

分布与 `bench.profiles.specs.PrefixHeavyProfile` 完全相同（同一 seed 下
`ReuseProfile(0.90).sample()` 与 `PrefixHeavyProfile().sample()` 逐条相同），
这条性质有测试守着（tests/test_prefix_reuse.py）——否则「复用率变化」的实验里
混进了第二个变量，曲线就没法读了（台账 C6）。
"""
from __future__ import annotations

from typing import List

from bench.profiles.base import MAX_OUTPUT_TOKENS, MAX_PROMPT_TOKENS, RequestSpec
from bench.profiles.specs import SYSTEM_PROMPT_TOKENS, _clamp


class ReuseProfile:
    """复用率 reuse∈[0,1]：按该比例让请求带上同一段 SYSTEM_PROMPT_TOKENS 长前缀。"""

    def __init__(self, reuse: float) -> None:
        value = float(reuse)
        if not 0.0 <= value <= 1.0:
            raise ValueError(f"reuse 必须在 [0, 1]，得到 {reuse}")
        self.reuse = value
        # Profile 协议要求有 name；写进 label 后从结果里一眼能看出这是哪一档
        self.name = f"reuse{value:g}"

    def sample(self, n: int, seed: int) -> List[RequestSpec]:
        if n <= 0:
            raise ValueError(f"n 必须为正，得到 {n}")
        import random

        rnd = random.Random(seed)
        specs: List[RequestSpec] = []
        for _ in range(n):
            max_tokens = _clamp(int(rnd.lognormvariate(5.3, 0.6)), 64, 1024)
            if rnd.random() < self.reuse:
                body = _clamp(int(rnd.lognormvariate(5.5, 0.5)), 64, 1024)
                specs.append(
                    RequestSpec(SYSTEM_PROMPT_TOKENS + body, max_tokens, SYSTEM_PROMPT_TOKENS)
                )
            else:
                prompt = _clamp(int(rnd.lognormvariate(6.0, 0.7)), 128, MAX_PROMPT_TOKENS)
                specs.append(RequestSpec(prompt, max_tokens, 0))
        return specs

    def __repr__(self) -> str:  # pragma: no cover - 只为日志好看
        return f"ReuseProfile(reuse={self.reuse:g})"


__all__ = ["ReuseProfile", "MAX_PROMPT_TOKENS", "MAX_OUTPUT_TOKENS"]
