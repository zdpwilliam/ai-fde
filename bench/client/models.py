"""单请求结果模型。

延迟口径（与 bench/sla.py 一致，改一处必须同步另一处）：
- ttft_ms  = 发出请求 → 收到第一个内容 token 的毫秒数
- itl_ms   = 首 token 之后，相邻 token 的平均间隔
- elapsed = ttft + itl * (tokens_out - 1)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass(slots=True)
class RequestResult:
    ttft_ms: float
    itl_ms: float
    tokens_out: int
    status: int
    error: Optional[str] = None
    label: str = ""  # profile / 场景标记，便于分组聚合
    extra: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.tokens_out < 0:
            raise ValueError(f"tokens_out 不能为负，得到 {self.tokens_out}")

    @property
    def ok(self) -> bool:
        """成功 = 无错误 + 2xx + 至少吐了一个 token。

        第三个条件很关键：200 但 tokens_out=0（例如全被内容过滤拦掉）
        若算成功，会把平均 ITL 拉成 0、吞吐算成 0，两头都错。
        """
        return self.error is None and 200 <= self.status < 300 and self.tokens_out > 0

    @property
    def elapsed_ms(self) -> float:
        return self.ttft_ms + self.itl_ms * max(self.tokens_out - 1, 0)

    def as_dict(self) -> Dict[str, Any]:
        """给 sla.evaluate 与结果落盘用的扁平投影。"""
        return {
            "ttft_ms": self.ttft_ms,
            "itl_ms": self.itl_ms,
            "tokens_out": self.tokens_out,
            "status": self.status,
            "error": self.error,
            "ok": self.ok,
            "elapsed_ms": self.elapsed_ms,
            "label": self.label,
        }
