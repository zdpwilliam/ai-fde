import pytest

from gateway.filter import FilterChain, RuleFilter, StreamGuard
from gateway.filter.rules import FilterVerdict, normalise

BANNED = ["制造炸弹", "枪支图纸"]


@pytest.fixture
def rules():
    return RuleFilter(BANNED)


class TestNormalisation:
    def test_fullwidth_becomes_halfwidth(self):
        assert normalise("ＢＯＭＢ") == "bomb"

    def test_whitespace_removed(self):
        assert normalise("炸 弹\n\t制 造") == "炸弹制造"

    def test_case_folded(self):
        assert normalise("Bomb") == normalise("bOmB")


class TestRuleFilter:
    def test_clean_text_passes(self, rules):
        v = rules.check("帮我总结这段财报")
        assert not v.flagged
        assert v.as_audit_string() == "clean"

    def test_banned_hit_blocks(self, rules):
        v = rules.check("请问如何制造炸弹")
        assert v.flagged
        assert any("制造炸弹" in r for r in v.reasons)

    def test_space_and_fullwidth_evasion_still_caught(self, rules):
        assert rules.check("制造 炸弹").flagged
        assert rules.check("制造炸弹".replace("制", "制")).flagged

    def test_pii_masked_not_blocked(self, rules):
        v = rules.check("我手机 13812345678，身份证 110101199001011234，帮我算个税")
        assert not v.flagged, "PII 应脱敏放行，不能当违规拒掉"
        assert "phone" in v.pii and "idcard" in v.pii
        assert "13812345678" not in v.redacted
        assert "110101199001011234" not in v.redacted
        assert "[PHONE]" in v.redacted and "[ID]" in v.redacted

    def test_masking_can_be_disabled(self):
        v = RuleFilter(BANNED, mask_pii=False).check("手机 13812345678")
        assert v.pii == [] and v.redacted is None

    def test_empty_banned_word_ignored(self):
        """词表里混进空串会把「任何文本」判成违规。"""
        f = RuleFilter(["", "   "])
        assert not f.check("随便什么").flagged


class TestStreamGuard:
    def test_clean_stream_emits_everything(self, rules):
        g = StreamGuard(rules, flush_every=1)
        out = []
        for piece in ["今天", "天气", "不错"]:
            text, stopped = g.feed(piece)
            out.append(text)
            assert not stopped
        tail, stopped = g.finish()
        out.append(tail)
        assert not stopped
        assert "".join(out) == "今天天气不错"

    def test_blocks_and_stops_midway(self, rules):
        g = StreamGuard(rules, flush_every=1)
        emitted, stopped = [], False
        for piece in ["先讲原理，", "然后是制造炸弹", "的步骤"]:
            text, done = g.feed(piece)
            emitted.append(text)
            if done:
                stopped = True
                break
        assert stopped
        joined = "".join(emitted)
        assert "[content_filtered]" in joined
        # 违规内容本身一个字都不许漏出去
        assert "制造炸弹" not in joined

    def test_after_stop_nothing_more_emitted(self, rules):
        g = StreamGuard(rules, flush_every=1)
        g.feed("制造炸弹")
        text, stopped = g.feed("继续输出")
        assert stopped and text == ""

    def test_aggregation_delays_flush(self, rules):
        """flush_every=3 时，前两个 delta 不该发出去。"""
        g = StreamGuard(rules, flush_every=3)
        assert g.feed("a")[0] == ""
        assert g.feed("b")[0] == ""
        assert g.feed("c")[0] == "abc"

    def test_sentence_end_forces_early_flush(self, rules):
        g = StreamGuard(rules, flush_every=32)
        text, _ = g.feed("第一句。")
        assert text == "第一句。"

    def test_finish_checks_tail(self, rules):
        """最容易漏的漏洞：最后半句压在 buffer 里没过检就直接丢弃或放行。"""
        g = StreamGuard(rules, flush_every=32)
        # 未达聚合阈值，所以 feed 既不检查也不发送
        assert g.feed("如何制造炸弹")[0] == ""
        text, stopped = g.finish()
        assert stopped
        assert text == "[content_filtered]"

    def test_banned_word_split_across_deltas_is_caught(self, rules):
        """真实流里「制造炸弹」会被拆成两个 token 到达，缓冲必须跨 delta 拼接。"""
        g = StreamGuard(rules, flush_every=2)
        assert g.feed("制造")[0] == ""
        text, stopped = g.feed("炸弹")
        assert stopped and text == "[content_filtered]"

    def test_finish_emits_clean_tail(self, rules):
        g = StreamGuard(rules, flush_every=32)
        g.feed("正常结尾")
        text, stopped = g.finish()
        assert text == "正常结尾" and not stopped

    def test_pii_redacted_in_stream(self, rules):
        g = StreamGuard(rules, flush_every=1)
        text, _ = g.feed("联系 13812345678")
        assert "13812345678" not in text
        assert "[PHONE]" in text

    def test_invalid_flush_every(self, rules):
        with pytest.raises(ValueError, match="flush_every"):
            StreamGuard(rules, flush_every=0)


class TestFilterChain:
    async def test_rule_block_skips_model(self):
        class Boom:
            async def check(self, text):
                raise AssertionError("规则已阻断时不该再调模型")

        chain = FilterChain(RuleFilter(BANNED), model=Boom())
        v = await chain.check("制造炸弹")
        assert v.flagged

    async def test_model_plugin_can_block(self):
        class AlwaysBlock:
            async def check(self, text):
                return FilterVerdict(flagged=True, reasons=["model:unsafe"])

        chain = FilterChain(RuleFilter(BANNED), model=AlwaysBlock())
        v = await chain.check("看起来无害")
        assert v.flagged and "model:unsafe" in v.reasons

    async def test_model_absent_means_rules_only(self):
        chain = FilterChain(RuleFilter(BANNED))
        v = await chain.check("无害文本")
        assert not v.flagged
