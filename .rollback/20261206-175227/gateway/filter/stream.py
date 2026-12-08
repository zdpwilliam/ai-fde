"""流式输出的边生成边检查。

核心约束（review focus）：**没检查过的文本一个字都不能先发给用户**。
所以内部必须缓冲 `_pending`，只有检查通过的才 flush。

三个容易漏的点：
1. 尾部：流结束时 `_pending` 里可能还压着半句，不调 finish() 就等于最后一句永远不检查。
2. 聚合粒度：逐 token 检查延迟最低但 CPU 最贵；按 N 个 token 聚合省 CPU，代价是
   用户最多要多等 N 个 token 才能看到字。`flush_every` 就是这个旋钮。
3. **包边界**：调大 `flush_every` 并不能解决跨 delta 拼接——「制造」在窗口末尾被判为
   干净发了出去，下一窗口的「炸弹」单独看也干净，拼起来才是违规。窗口从 1 调到 32，
   只是把泄漏点从第 1 个 token 挪到第 32 个 token。真正管用的是**只发「再往后接什么
   都拼不出禁词」的部分**（见 `_holdback_len`）：把末尾恰好是某条禁词前缀的字符留在
   缓冲区，其余立刻下发。于是默认 `flush_every=1` 也能捕获分散在两个 delta 里的违规词，
   而延迟不受影响。
"""

import re
from typing import Sequence, Tuple

from gateway.filter.rules import FilterVerdict, RuleFilter, normalise

__all__ = ["StreamGuard", "SENTENCE_END"]

SENTENCE_END = "。！？.!?\n"

# 末尾连续「数字 + 空白」段：归一化会吃掉空白，所以手机号/身份证被空格拆开也要
# 当成同一段来数长度。
_DIGIT_RUN = re.compile(r"[\d\s]*$")
_PHONE_PREFIX = re.compile(r"1[3-9]\d{0,9}$")
_ID_PREFIX = re.compile(r"\d{0,17}$")


def _pii_hold_len(text: str) -> int:
    """末尾这段数字还可能长成手机号/身份证吗？是则返回要压住的原始字符数。

    和禁词前缀同一类问题：`138` 单独发出去了，后面的 `12345678` 再怎么脱敏，
    完整号码用户已经能拼出来。数字段一旦满 11 位（手机号）或 18 位（身份证）
    就交给 `RuleFilter.check` 去替换，不再额外压。
    """
    run = _DIGIT_RUN.search(text).group(0)  # 必然匹配（可以是空串）
    digits = run.replace(" ", "")
    if not digits:
        return 0
    if len(digits) < 11 and _PHONE_PREFIX.fullmatch(digits):
        return len(run)
    if len(digits) < 18 and _ID_PREFIX.fullmatch(digits):
        return len(run)
    return 0


def _holdback_len(text: str, needles: Sequence[str]) -> int:
    """返回 `text` 末尾需要继续压住、暂不下发的**原始字符数**。

    判据：某个后缀归一化后是某条禁词的**真前缀**（`制造` 之于 `制造炸弹`）。
    这段文字单独看无害，但接上后续 delta 就可能拼出禁词，不能发。
    末尾不是任何禁词的前缀时返回 0（绝大多数情况），整段照发。

    归一化会删空白、折叠全角，所以不能只按原始长度截断：这里逐字往左扩，
    看「归一化后是否仍是某条禁词的前缀」，直到归一化长度追平最长禁词为止
    （归一化长度随后缀变长单调不减，一旦追平就不可能再是「真前缀」）。
    """
    if not text or not needles:
        return 0
    longest = max(len(n) for n in needles)
    best = 0
    k = 0
    while k < len(text):
        k += 1
        tail = normalise(text[-k:])
        if not tail:
            continue  # 纯空白：归一化后为空，继续往左扩
        if len(tail) >= longest:
            break
        if any(n.startswith(tail) for n in needles):
            best = k
    return max(best, _pii_hold_len(text))


class StreamGuard:
    def __init__(
        self,
        flt: RuleFilter,
        *,
        flush_every: int = 1,
        marker: str = "[content_filtered]",
        hold_prefixes: bool = True,
    ) -> None:
        if flush_every < 1:
            raise ValueError("flush_every 至少为 1")
        self._flt = flt
        self._flush_every = flush_every
        self._marker = marker
        self._needles: Tuple[str, ...] = tuple(getattr(flt, "needles", ())) if hold_prefixes else ()
        self._pending = ""
        self._since_check = 0
        self._stopped = False
        self.verdict: FilterVerdict = FilterVerdict()

    @property
    def stopped(self) -> bool:
        return self._stopped

    @property
    def pending(self) -> str:
        """还压在缓冲区里的尾巴（测试与排查用，不能拿它当「已经发出去的文本」。）"""
        return self._pending

    def feed(self, delta: str) -> Tuple[str, bool]:
        """返回 (可以发给用户的文本, 是否已终止)。"""
        if self._stopped:
            return "", True
        if not delta:
            return "", False

        self._pending += delta
        self._since_check += 1
        sentence_end = delta[-1] in SENTENCE_END
        if self._since_check < self._flush_every and not sentence_end:
            return "", False

        return self._drain()

    def finish(self) -> Tuple[str, bool]:
        """流结束：把缓冲里剩下的也过一遍。

        与 `feed` 的唯一区别是不再保留「可能是禁词前缀」的尾巴——流都结束了，
        不会再有后续字符把它补成禁词，压着不放就是丢字。
        """
        if self._stopped:
            return "", True
        if not self._pending:
            return "", False
        return self._drain(release_tail=True)

    def _drain(self, *, release_tail: bool = False) -> Tuple[str, bool]:
        self.verdict = self._flt.check(self._pending)
        self._since_check = 0
        if self.verdict.flagged:
            self._stopped = True
            self._pending = ""
            return self._marker, True
        out = self.verdict.redacted if self.verdict.changed else self._pending
        hold = 0 if release_tail else _holdback_len(out, self._needles)
        if hold:
            self._pending = out[len(out) - hold:]
            out = out[: len(out) - hold]
        else:
            self._pending = ""
        return out, False
