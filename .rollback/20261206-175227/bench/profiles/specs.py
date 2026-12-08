"""四种负载 profile 的具体分布。

分布参数的选择依据：配合 15-私有化部署与成本模型.md 的基线（32B INT4 单流 ~180 tok/s），
让 8k 上下文请求占比与长尾形状能真实打穿 standard 档 SLA，而不是人造极端值。
"""
from __future__ import annotations

import random
from typing import List

from bench.profiles.base import (
    MAX_OUTPUT_TOKENS,
    MAX_PROMPT_TOKENS,
    RequestSpec,
)

# 复用的 system prompt 长度。800 token 约等于一份带 few-shot 示例的系统提示，
# 也是 prefix cache 实验（C6）里 90% 复用率的物理来源。
SYSTEM_PROMPT_TOKENS = 800


def _clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, value))


class FixedProfile:
    """定长基线：所有请求同形，用来和公开 benchmark 数字对齐。"""

    name = "fixed"
    PROMPT_TOKENS = 1024
    OUTPUT_TOKENS = 256

    def sample(self, n: int, seed: int) -> List[RequestSpec]:
        return [RequestSpec(self.PROMPT_TOKENS, self.OUTPUT_TOKENS) for _ in range(n)]


class RealisticProfile:
    """真实分布：对数正态 prompt（长尾）+ 20% 请求带 system prompt。"""

    name = "realistic"
    SYSTEM_PROMPT_RATIO = 0.20

    def sample(self, n: int, seed: int) -> List[RequestSpec]:
        rnd = random.Random(seed)
        specs: List[RequestSpec] = []
        for _ in range(n):
            if rnd.random() < self.SYSTEM_PROMPT_RATIO:
                body = _clamp(
                    int(rnd.lognormvariate(5.6, 0.6)),
                    128,
                    MAX_PROMPT_TOKENS - SYSTEM_PROMPT_TOKENS,
                )
                prompt = SYSTEM_PROMPT_TOKENS + body
                shared = SYSTEM_PROMPT_TOKENS
            else:
                prompt = _clamp(int(rnd.lognormvariate(6.0, 0.7)), 128, MAX_PROMPT_TOKENS)
                shared = 0
            max_tokens = _clamp(int(rnd.lognormvariate(5.3, 0.7)), 64, MAX_OUTPUT_TOKENS)
            specs.append(RequestSpec(prompt, max_tokens, shared))
        return specs


class PrefixHeavyProfile:
    """高复用：90% 请求共享同一段 800 token system prompt，用于量化 prefix cache 收益。"""

    name = "prefix_heavy"
    REUSE_RATIO = 0.90

    def sample(self, n: int, seed: int) -> List[RequestSpec]:
        rnd = random.Random(seed)
        specs: List[RequestSpec] = []
        for _ in range(n):
            max_tokens = _clamp(int(rnd.lognormvariate(5.3, 0.6)), 64, 1024)
            if rnd.random() < self.REUSE_RATIO:
                body = _clamp(int(rnd.lognormvariate(5.5, 0.5)), 64, 1024)
                specs.append(
                    RequestSpec(
                        SYSTEM_PROMPT_TOKENS + body,
                        max_tokens,
                        SYSTEM_PROMPT_TOKENS,
                    )
                )
            else:
                prompt = _clamp(int(rnd.lognormvariate(6.0, 0.7)), 128, MAX_PROMPT_TOKENS)
                specs.append(RequestSpec(prompt, max_tokens, 0))
        return specs


class MixedProfile:
    """混合长尾：10% 请求 4k+ prompt，专门用来打穿 SLA。"""

    name = "mixed"
    TAIL_RATIO = 0.10

    def sample(self, n: int, seed: int) -> List[RequestSpec]:
        rnd = random.Random(seed)
        specs: List[RequestSpec] = []
        for _ in range(n):
            if rnd.random() < self.TAIL_RATIO:
                prompt = int(rnd.uniform(4096, MAX_PROMPT_TOKENS))
                max_tokens = int(rnd.uniform(1024, 2048))
            else:
                prompt = _clamp(int(rnd.lognormvariate(6.0, 0.6)), 128, 2048)
                max_tokens = _clamp(int(rnd.lognormvariate(5.3, 0.6)), 64, 512)
            specs.append(RequestSpec(prompt, max_tokens, 0))
        return specs
