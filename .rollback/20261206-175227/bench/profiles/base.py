"""请求规格与 profile 协议。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Protocol, runtime_checkable

# 与 B3 决议一致：BF16 单卡只能跑 4K 上下文，网格与 profile 都以 8192 为上界。
MAX_PROMPT_TOKENS = 8192
MAX_OUTPUT_TOKENS = 4096


@dataclass(frozen=True, slots=True)
class RequestSpec:
    """一条压测请求的形状。

    shared_prefix_tokens 是「与其他请求共享的前缀长度」，用于控制 prefix cache 命中率：
    同一段 system prompt 在不同请求里重复出现时，vLLM 的 automatic prefix caching 才能命中。
    """

    prompt_tokens: int
    max_tokens: int
    shared_prefix_tokens: int = 0

    def __post_init__(self) -> None:
        if self.prompt_tokens <= 0:
            raise ValueError(f"prompt_tokens 必须为正，得到 {self.prompt_tokens}")
        if self.max_tokens <= 0:
            raise ValueError(f"max_tokens 必须为正，得到 {self.max_tokens}")
        if self.shared_prefix_tokens < 0:
            raise ValueError(f"shared_prefix_tokens 不能为负，得到 {self.shared_prefix_tokens}")
        if self.shared_prefix_tokens > self.prompt_tokens:
            raise ValueError(
                f"shared_prefix_tokens({self.shared_prefix_tokens}) 不能超过 "
                f"prompt_tokens({self.prompt_tokens})"
            )


@runtime_checkable
class Profile(Protocol):
    """负载生成器。必须对同一 (n, seed) 完全可复现。"""

    name: str

    def sample(self, n: int, seed: int) -> List[RequestSpec]:
        ...
