"""T3-a: SSE 解析必须扛住半包与断流。

「半包断流」是计划里点名的 review focus：
压测本身会把服务打到极限，chunk 边界一定不会落在事件边界上。
解析器若按「一次 read 一个事件」实现，TTFT 与 tokens_out 全都会算错。
"""
import pytest

from bench.client.sse import SSEParser


def collect(parser: SSEParser, chunks):
    out = []
    for c in chunks:
        out.extend(parser.feed(c))
    return out


class TestSingleEvent:
    def test_one_event_one_chunk(self):
        p = SSEParser()
        assert collect(p, ['data: {"a":1}\n\n']) == ['{"a":1}']

    def test_event_without_trailing_blank_line_stays_buffered(self):
        """"data: x\n" 之后还没有空行，说明事件未结束，不能提前吐出。"""
        p = SSEParser()
        assert collect(p, ["data: x\n"]) == []
        assert collect(p, ["\n"]) == ["x"]

    def test_two_events_one_chunk(self):
        p = SSEParser()
        assert collect(p, ['data: 1\n\ndata: 2\n\n']) == ["1", "2"]


class TestHalfPackets:
    def test_split_mid_data_line(self):
        p = SSEParser()
        assert collect(p, ['data: {"cho', 'ices":[{"delta"', ':{"content":"你"}}]}\n\n']) == [
            '{"choices":[{"delta":{"content":"你"}}]}'
        ]

    def test_split_between_data_keyword_and_colon(self):
        p = SSEParser()
        assert collect(p, ["da", "ta", ": hi\n\n"]) == ["hi"]

    def test_event_split_across_three_chunks_with_blank_line_last(self):
        p = SSEParser()
        assert collect(p, ["data: a\n", "\n", ""]) == ["a"]
        assert p.feed("") == []

    def test_crlf_line_endings(self):
        p = SSEParser()
        assert collect(p, ["data: a\r\n\r\n"]) == ["a"]


class TestProtocolDetails:
    def test_comment_line_ignored(self):
        p = SSEParser()
        assert collect(p, [": ping\n\n"]) == []

    def test_comment_before_data_in_same_event(self):
        p = SSEParser()
        assert collect(p, [": keep-alive\ndata: x\n\n"]) == ["x"]

    def test_multiline_data_joined_with_newline(self):
        p = SSEParser()
        assert collect(p, ["data: line1\ndata: line2\n\n"]) == ["line1\nline2"]

    def test_done_sentinel_passed_through(self):
        p = SSEParser()
        assert collect(p, ["data: [DONE]\n\n"]) == ["[DONE]"]

    def test_field_without_space_is_accepted(self):
        """规范允许 "data:x"（冒号后空格可选）。"""
        p = SSEParser()
        assert collect(p, ["data:x\n\n"]) == ["x"]

    def test_empty_data_yields_empty_string(self):
        p = SSEParser()
        assert collect(p, ["data:\n\n"]) == [""]


class TestTruncation:
    def test_partial_event_at_stream_end_is_discarded_not_emitted(self):
        """服务被压垮时连接会断在半包上：不能把残包当完整事件算一个 token。"""
        p = SSEParser()
        assert collect(p, ['data: {"partial": tru']) == []
        assert p.buffered == 'data: {"partial": tru'

    def test_parser_reusable_after_reset(self):
        p = SSEParser()
        collect(p, ["data: a\n\n"])
        p.reset()
        assert p.buffered == ""
        assert collect(p, ["data: b\n\n"]) == ["b"]
