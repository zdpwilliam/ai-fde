"""规则型内容过滤 + PII 脱敏。

两个必须分开的概念：
- **flagged（必须阻断）**：命中硬禁词，直接 400，不进模型。
- **redacted（脱敏放行）**：命中手机号/身份证，替换后照常推理。

把它们混成一个 bool 是常见错误：结果是「用户想算题，因为题目里有手机号被拒了」（体验崩）
或「真违规内容脱敏后照发」（风险漏）。

归一化不可省：`炸 弹`、`ＢＯＭＢ`、`Bomb` 都能绕过只做子串匹配的表。
"""

import re
import unicodedata
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

__all__ = ["FilterVerdict", "RuleFilter", "normalise"]

_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_IDCARD = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")


def normalise(text: str) -> str:
    """NFKC（全角→半角）+ 去全部空白 + 转小写。"""
    folded = unicodedata.normalize("NFKC", text)
    return "".join(folded.split()).lower()


@dataclass(slots=True)
class FilterVerdict:
    flagged: bool = False
    reasons: List[str] = field(default_factory=list)
    pii: List[str] = field(default_factory=list)
    redacted: Optional[str] = None

    @property
    def changed(self) -> bool:
        return self.redacted is not None

    def as_audit_string(self) -> str:
        """写进审计 filter_verdict 字段的紧凑形式。"""
        parts = []
        if self.flagged:
            parts.append("blocked:" + ",".join(self.reasons))
        if self.pii:
            parts.append("pii:" + ",".join(self.pii))
        return ";".join(parts) or "clean"


class RuleFilter:
    def __init__(self, banned: Sequence[str], *, mask_pii: bool = True) -> None:
        self._banned = [(w, normalise(w)) for w in banned if normalise(w)]
        self._mask_pii = mask_pii

    @property
    def needles(self) -> Tuple[str, ...]:
        """归一化后的禁词表（只读）。

        流式过滤需要它回答一个子串匹配回答不了的问题：「这段尾巴单独看无害，
        但接上后面的字会不会拼出禁词」。没有这张表就只能靠加大聚合窗口兜，
        而窗口边界照样漏（见 StreamGuard 的 `_holdback_len`）。
        """
        return tuple(needle for _, needle in self._banned)

    def check(self, text: str) -> FilterVerdict:
        verdict = FilterVerdict()
        haystack = normalise(text)
        for original, needle in self._banned:
            if needle in haystack:
                verdict.flagged = True
                verdict.reasons.append(f"banned:{original}")

        if self._mask_pii:
            masked = text
            if _IDCARD.search(masked):
                verdict.pii.append("idcard")
                masked = _IDCARD.sub("[ID]", masked)
            if _PHONE.search(masked):
                verdict.pii.append("phone")
                masked = _PHONE.sub("[PHONE]", masked)
            if verdict.pii:
                verdict.redacted = masked
        return verdict
