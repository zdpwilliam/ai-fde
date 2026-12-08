"""契约模块的单测：只验形状，不碰服务、不碰网络。

契约是「对外承诺」的代码化身，它出错的表现是客户端解析失败——
那类问题在集成测试里往往只表现为一句 "KeyError"，很难定位到根因。
放在这里逐字段锁死，成本最低。
"""

import json

from types import SimpleNamespace
from urllib.parse import unquote

import pytest

import gateway.contract as contract


class TestChatCompletion:
    def _body(self, **kw):
        base = dict(
            response_id="chatcmpl-7",
            created=1767225600,
            model="Qwen2.5-32B-Instruct-AWQ",
            content="答案",
            prompt_tokens=5,
            completion_tokens=3,
        )
        base.update(kw)
        return contract.chat_completion(**base)

    def test_top_level_keys_are_exactly_the_standard_set(self):
        body = self._body()
        assert set(body) == {"id", "object", "created", "model", "choices", "usage"}
        assert body["object"] == "chat.completion"
        assert body["id"] == "chatcmpl-7"
        assert body["created"] == 1767225600

    def test_choices_carry_role_and_content(self):
        body = self._body()
        assert isinstance(body["choices"], list) and len(body["choices"]) == 1
        choice = body["choices"][0]
        assert choice["index"] == 0
        assert choice["message"] == {"role": "assistant", "content": "答案"}
        assert choice["finish_reason"] == "stop"

    def test_finish_reason_is_passed_through(self):
        body = self._body(finish_reason=contract.FINISH_CONTENT_FILTER)
        assert body["choices"][0]["finish_reason"] == "content_filter"

    def test_usage_totals_add_up(self):
        assert self._body()["usage"] == {
            "prompt_tokens": 5,
            "completion_tokens": 3,
            "total_tokens": 8,
        }

    @pytest.mark.parametrize("field", ["content", "route", "route_reason", "filter", "audit_id"])
    def test_gateway_facts_never_leak_into_body(self, field):
        assert field not in self._body()


class TestChatChunk:
    def test_empty_content_has_empty_delta(self):
        chunk = contract.chat_chunk(
            response_id="chatcmpl-x", created=1, model="m", finish_reason="stop"
        )
        assert chunk["object"] == "chat.completion.chunk"
        assert chunk["choices"][0]["delta"] == {}
        assert chunk["choices"][0]["finish_reason"] == "stop"
        assert "usage" not in chunk

    def test_content_goes_into_delta(self):
        chunk = contract.chat_chunk(response_id="chatcmpl-x", created=1, model="m", content="好")
        assert chunk["choices"][0]["delta"] == {"content": "好"}

    def test_usage_only_when_asked(self):
        chunk = contract.chat_chunk(
            response_id="chatcmpl-x",
            created=1,
            model="m",
            chunk_usage=contract.usage(prompt_tokens=2, completion_tokens=4),
        )
        assert chunk["usage"]["total_tokens"] == 6

    @pytest.mark.parametrize("field", ["route", "route_reason", "filter", "audit_id"])
    def test_frames_stay_standard(self, field):
        assert field not in contract.chat_chunk(response_id="i", created=1, model="m")


class TestSse:
    def test_frame_is_one_data_line_plus_blank_line(self):
        raw = contract.sse_frame({"a": "中文"})
        assert raw.startswith(b"data: ")
        assert raw.endswith(b"\n\n")
        assert json.loads(raw[len(b"data: ") :]) == {"a": "中文"}

    def test_done_marker_is_exact(self):
        assert contract.SSE_DONE == b"data: [DONE]\n\n"


class TestErrorBody:
    def test_four_keys_always_present(self):
        body = contract.error_body(code=contract.CODE_INVALID_REQUEST, message="坏了")
        assert set(body["error"]) == {"message", "type", "code", "param"}
        assert body["error"]["param"] is None

    def test_type_is_derived_from_code(self):
        cases = {
            contract.CODE_CONTENT_FILTERED_INPUT: "invalid_request_error",
            contract.CODE_INVALID_REQUEST: "invalid_request_error",
            contract.CODE_UNAUTHORIZED: "authentication_error",
            contract.CODE_PERMISSION_DENIED: "permission_error",
            contract.CODE_UPSTREAM_ERROR: "server_error",
            contract.CODE_AUDIT_UNAVAILABLE: "server_error",
        }
        for code, expected in cases.items():
            assert contract.error_body(code=code, message="x")["error"]["type"] == expected

    def test_param_is_kept_for_validation_errors(self):
        body = contract.error_body(
            code=contract.CODE_INVALID_REQUEST, message="max_tokens 越界", param="max_tokens"
        )
        assert body["error"]["param"] == "max_tokens"

    def test_code_for_status_covers_every_raised_status(self):
        assert contract.code_for_status(400) == contract.CODE_INVALID_REQUEST
        assert contract.code_for_status(401) == contract.CODE_UNAUTHORIZED
        assert contract.code_for_status(403) == contract.CODE_PERMISSION_DENIED
        assert contract.code_for_status(422) == contract.CODE_INVALID_REQUEST
        assert contract.code_for_status(429) == contract.CODE_RATE_LIMIT_EXCEEDED
        assert contract.code_for_status(502) == contract.CODE_UPSTREAM_ERROR
        assert contract.code_for_status(503) == contract.CODE_AUDIT_UNAVAILABLE
        # 没登记的状态码也要有码，不能返回 null
        assert contract.code_for_status(418) == contract.CODE_SERVER_ERROR
        # 429 曾经是占位映射，回归到 invalid_request 就说明有人改坏了
        assert contract.code_for_status(429) != contract.CODE_INVALID_REQUEST


class TestHeaders:
    def test_omits_missing_facts_instead_of_faking_them(self):
        assert contract.headers() == {}

    def test_all_three_when_provided(self):
        h = contract.headers(route="awq", filter_note="clean", audit_id=12)
        assert h == {
            "X-Gateway-Route": "awq",
            "X-Gateway-Filter": "clean",
            "X-Gateway-Audit-Id": "12",
        }

    def test_audit_id_is_decimal_string(self):
        assert contract.headers(audit_id=0)["X-Gateway-Audit-Id"] == "0"

    def test_filter_note_with_chinese_is_percent_encoded(self):
        """HTTP 头只能是 latin-1，中文禁词必须可逆编码后再放进去。"""
        h = contract.headers(filter_note="blocked_output:banned:制造炸弹")
        value = h["X-Gateway-Filter"]
        assert value.startswith("blocked_output:banned:")
        value.encode("latin-1")  # 编不出来就是失败
        from urllib.parse import unquote

        assert unquote(value).endswith("制造炸弹")

    def test_ascii_filter_note_is_left_readable(self):
        assert contract.headers(filter_note="pii:phone")["X-Gateway-Filter"] == "pii:phone"

    def test_streaming_placeholder_exists(self):
        assert contract.FILTER_STREAMING == "streaming"

    def test_quota_adds_six_integer_headers(self):
        quota = SimpleNamespace(
            req_limit=10, req_remaining=3, req_reset=42,
            token_limit=1000, token_remaining=934, token_reset=17,
        )
        h = contract.headers(route="awq", audit_id=7, quota=quota)
        assert h["X-RateLimit-Limit"] == "10"
        assert h["X-RateLimit-Remaining"] == "3"
        assert h["X-RateLimit-Reset"] == "42"
        assert h["X-Token-Quota-Limit"] == "1000"
        assert h["X-Token-Quota-Remaining"] == "934"
        assert h["X-Token-Quota-Reset"] == "17"
        # 头只能是字符串，写 int 会让 starlette 直接抛
        for value in h.values():
            assert isinstance(value, str)

    def test_quota_absent_leaves_no_quota_headers(self):
        h = contract.headers(route="awq")
        assert not [k for k in h if k.startswith("X-RateLimit") or k.startswith("X-Token-Quota")]


class TestRouteReasonHeader:
    """D78：理由始终下发，中文按 UTF-8 percent-encoding，缺省不发不编造。"""

    def test_reason_is_percent_encoded_and_reversible(self):
        h = contract.headers(route="awq", route_reason="常规请求: 走 AWQ-4bit")
        raw = h[contract.HEADER_ROUTE_REASON]
        assert raw.isascii(), "HTTP 头装不下中文，必须编码"
        assert unquote(raw) == "常规请求: 走 AWQ-4bit"

    def test_ascii_reason_stays_readable(self):
        h = contract.headers(route="bf16", route_reason="long-context")
        assert h[contract.HEADER_ROUTE_REASON] == "long-context"

    def test_no_reason_no_header(self):
        h = contract.headers(route="awq")
        assert contract.HEADER_ROUTE_REASON not in h
