"""过滤链：规则永远开，模型审核是可选插件（FILTER_MODEL_ENABLED=false 时完全不加载）。"""

from typing import List, Optional, Protocol

from gateway.filter.rules import FilterVerdict, RuleFilter, normalise
from gateway.filter.stream import SENTENCE_END, StreamGuard

__all__ = ["FilterVerdict", "RuleFilter", "StreamGuard", "SENTENCE_END", "FilterChain", "FilterModel"]


class FilterModel(Protocol):
    """可选审核模型。返回 flagged 即阻断。默认关闭——它会带来 200~800ms 额外延迟，
    而规则表对「明显违规」这一档已经够用。"""

    async def check(self, text: str) -> FilterVerdict: ...


class FilterChain:
    def __init__(self, rules: RuleFilter, model: Optional[FilterModel] = None) -> None:
        self._rules = rules
        self._model = model

    @property
    def rules(self) -> RuleFilter:
        """规则层本体。流式守卫要拿它的禁词表做「前缀保留」，见 StreamGuard。"""
        return self._rules

    async def check(self, text: str) -> FilterVerdict:
        verdict = self._rules.check(text)
        if verdict.flagged or self._model is None:
            return verdict
        extra = await self._model.check(text)
        if extra.flagged:
            verdict.flagged = True
            verdict.reasons.extend(extra.reasons)
        return verdict
