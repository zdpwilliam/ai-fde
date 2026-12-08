"""用量结算：把「上游给的」与「我们估的」分开，并标出来源。

为什么需要这一层：
    上游 vLLM 的响应里本来就有 `usage.prompt_tokens` / `usage.completion_tokens`，
    网关此前只取了后者，输入侧一直用「客户端自报」或「字数估算」。
    于是同一行台账里，一个数可能是模型服务说的、另一个是字数除出来的，对账时无法分辨。
    这一层只做一件事：判定哪些数来自上游、哪些是估的，并把结论标出来。

为什么混算整条标估算：
    只给一半的 upstream 值（比如有 completion 没有 prompt）时，若标 upstream，
    对账人会相信整行而其中一半是猜的。宁可整条保守。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

__all__ = ["SOURCE_UPSTREAM", "SOURCE_ESTIMATE", "Settled", "settle_usage"]

# 台账里只允许出现这两种取值，不设第三种。
SOURCE_UPSTREAM = "upstream"
SOURCE_ESTIMATE = "estimate"


@dataclass(slots=True)
class Settled:
    """一次请求的最终用量。`source` 说明这两个数可不可直接入账。"""

    prompt_tokens: int
    completion_tokens: int
    source: str

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


def _as_count(value: Any) -> Optional[int]:
    """只认非负整数（含数字字符串）；布尔、负数、其它类型一律当缺失。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def settle_usage(
    usage: Optional[Dict[str, Any]],
    *,
    fallback_in: int,
    fallback_out: int,
) -> Settled:
    """结算一次请求的用量。

    `usage` 是上游响应里的原始字典（非流式取响应体、流式取末帧），可能为空。
    `fallback_*` 是调用方手里的估算值：输入侧来自自报或字数估，输出侧来自已收字数。
    """
    payload: Dict[str, Any] = usage or {}
    upstream_in = _as_count(payload.get("prompt_tokens"))
    upstream_out = _as_count(payload.get("completion_tokens"))

    if upstream_in is not None and upstream_out is not None:
        return Settled(upstream_in, upstream_out, SOURCE_UPSTREAM)

    prompt = upstream_in if upstream_in is not None else max(0, int(fallback_in))
    completion = upstream_out if upstream_out is not None else max(0, int(fallback_out))
    return Settled(prompt, completion, SOURCE_ESTIMATE)
