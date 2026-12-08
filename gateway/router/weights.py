"""按权重分流（D136–D147）。

规则路由回答的是「必须走哪台」（长上下文、结构化输出装不进 AWQ）；
这里回答的是「都行的时候怎么分」。两者不能混：规则是**正确性**约束，
权重是**容量**约束——权重永远不能把必须走 bf16 的请求拉回 awq。

三个性质：

1. **同一主体始终落在同一端点**：按 `sha256(sub)` 取桶，不看请求序号。
   否则同一个租户的两次调用可能命中不同机器，缓存全冷、计费口径也会被问住。
2. **配置坏了不拦服务**：非法值告警后丢该项；全丢就等于不启用权重（全走默认端点）。
3. **未配置的端点权重归零**：`bf16` 没配地址时，30% 的流量不该变成 502，
   而应该回到 awq——降级可见（理由头会写），但不失败。
"""

import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from gateway.router.endpoints import ENDPOINT_AWQ, ENDPOINT_BF16

__all__ = [
    "RouteWeights",
    "choose_endpoint",
    "load_weights",
    "parse_weights",
    "pick_endpoint",
]

log = logging.getLogger("gateway.router.weights")

_BUCKETS = 10_000  # 万分位精度：1% 的档位也能表达，够用且不会让分布过于集中


@dataclass(frozen=True, slots=True)
class RouteWeights:
    """一张权重表。空表表示未启用（全部走默认端点）。"""

    weights: Tuple[Tuple[str, int], ...] = ()

    @property
    def enabled(self) -> bool:
        return bool(self.weights) and sum(w for _, w in self.weights) > 0

    def total(self) -> int:
        return sum(w for _, w in self.weights)

    def share(self, endpoint: str) -> int:
        for name, weight in self.weights:
            if name == endpoint:
                return weight
        return 0

    def as_dict(self) -> Dict[str, int]:
        return {name: weight for name, weight in self.weights}


def load_weights(raw: Optional[str]) -> RouteWeights:
    """解析 `ROUTE_WEIGHTS`（JSON）。认不出的键与非法值一律丢弃并告警。

    为什么不抛错：权重配错的最坏后果是「分流比例不对」，而启动失败是「服务没了」。
    但必须告警——否则「bf16 明明配了 30% 却一台都没用上」要查很久。
    """
    if raw is None or not raw.strip():
        return RouteWeights()
    try:
        parsed = json.loads(raw)
    except ValueError:
        log.warning("ROUTE_WEIGHTS=%r 不是合法 JSON，按未配置处理（全部走 awq）", raw)
        return RouteWeights()
    if not isinstance(parsed, dict):
        log.warning("ROUTE_WEIGHTS 应为对象，实际是 %s，按未配置处理", type(parsed).__name__)
        return RouteWeights()

    weights = []
    for key, value in parsed.items():
        name = str(key).strip()
        if name not in (ENDPOINT_AWQ, ENDPOINT_BF16):
            log.warning("ROUTE_WEIGHTS 里的端点 %r 不认识，已忽略", name)
            continue
        try:
            weight = int(value)
        except (TypeError, ValueError):
            log.warning("ROUTE_WEIGHTS[%s]=%r 不是整数，已忽略", name, value)
            continue
        if weight < 0:
            log.warning("ROUTE_WEIGHTS[%s]=%r 是负数，已忽略", name, value)
            continue
        weights.append((name, weight))
    return RouteWeights(tuple(weights))


def _bucket_of(sub: str) -> int:
    """主体 → [0, 10000) 的稳定桶号。用 sha256 而不是 hash()：后者跨进程不稳定。"""
    digest = hashlib.sha256(sub.encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % _BUCKETS


def choose_endpoint(
    weights: RouteWeights,
    sub: str,
    *,
    allow_bf16: bool,
) -> Optional[str]:
    """返回权重选中的端点；未启用权重时返回 `None`（交给默认规则）。

    `allow_bf16=False`（没配 bf16 地址）时把它的权重按 0 处理——
    这样 70/30 会退化成「全部 awq」，而不是 30% 的请求打到不存在的机器。
    """
    if not weights.enabled:
        return None
    table = [
        (name, weight if (name != ENDPOINT_BF16 or allow_bf16) else 0)
        for name, weight in weights.weights
    ]
    total = sum(weight for _, weight in table)
    if total <= 0:
        return None
    bucket = _bucket_of(sub) % total
    upto = 0
    for name, weight in table:
        upto += weight
        if bucket < upto:
            return name
    return table[-1][0]


# `parse_weights` / `pick_endpoint` 是 spec 里约定的名字（tasks 1.1），
# 与 `load_weights` / `choose_endpoint` 同义，保留一组别名免得两处各写一份实现。
parse_weights = load_weights
pick_endpoint = choose_endpoint
