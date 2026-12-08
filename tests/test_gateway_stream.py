"""流式端点（`stream=true`）的端到端测试。

与非流式测试同一套替身：Fake 上游 + 内存审计，不碰网络。
重点锁死两件事：
1. 违规词出现在第 37 个字时，用户只收到前 36 个字，之后是 [content_filtered]。
2. 分散在两个 delta 里的违规词同样拦得住（这是「调大聚合窗口」拦不住的）。
"""

import json

import httpx
import pytest
from urllib.parse import unquote
from fastapi.testclient import TestClient

from gateway.audit import AuditLog, AuditSpool, GENESIS
from gateway.auth.tokens import issue_token
from gateway.main import (
    STREAM_MARKER,
    HttpxUpstream,
    Settings,
    UpstreamError,
    app,
    build_server,
)

SECRET = "dev-secret-change-me"
BANNED = ("制造炸弹", "枪支图纸")


class StreamingUpstream:
    """把预设的 delta 序列当流吐出来；`fail_after` 模拟流到一半上游炸了。"""

    def __init__(self, deltas, *, fail_after=None, tokens_out=None):
        self.deltas = list(deltas)
        self.fail_after = fail_after
        self.payloads = []
        self._tokens_out = tokens_out

    async def chat(self, payload):  # Protocol 里还有它，但流式测试不该走这里
        raise AssertionError("stream=true 时不应调用非流式 chat()")

    async def stream_chat(self, payload):
        self.payloads.append(payload)
        for i, delta in enumerate(self.deltas):
            if self.fail_after is not None and i >= self.fail_after:
                raise RuntimeError("upstream exploded")
            yield {
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": delta}, "finish_reason": None}],
            }
        yield {
            "object": "chat.completion.chunk",
            "choices": [],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": self._tokens_out if self._tokens_out is not None else len(self.deltas),
            },
        }


class FailingFirstChunkUpstream(StreamingUpstream):
    async def stream_chat(self, payload):
        self.payloads.append(payload)
        raise RuntimeError("connect refused")
        yield  # pragma: no cover - 让函数保持 async generator


class FailingAuditBackend:
    async def last_hash(self):
        return GENESIS

    async def insert(self, row):
        raise RuntimeError("connect to postgres failed")

    async def rows(self):
        return []


@pytest.fixture
def make_client():
    def _make(upstream, backend=None, spool_dir=None, upstreams=None, **kw):
        kw.setdefault("banned", BANNED)
        settings = Settings(**kw)
        srv = build_server(settings, upstream=upstream, upstreams=upstreams)
        if backend is not None:
            spool = AuditSpool(spool_dir) if spool_dir is not None else None
            srv.audit = AuditLog(backend, full_text=settings.full_audit_text, spool=spool)
        app.state.srv = srv
        return TestClient(app), srv

    return _make


def auth(role: str = "admin", sub: str = "u") -> dict:
    return {"Authorization": f"Bearer {issue_token(SECRET, sub=sub, role=role, ttl_s=300)}"}


def body(**kw):
    payload = {"messages": [{"role": "user", "content": "你好"}], "max_tokens": 64, "stream": True}
    payload.update(kw)
    return payload


def parse_sse(text: str):
    """把 SSE 响应拆成 chunk 列表；`[DONE]` 单独用 has_done 判断。"""
    frames = []
    done = False
    for block in text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        if block == "data: [DONE]":
            done = True
            continue
        assert block.startswith("data: "), block
        frames.append(json.loads(block[len("data: "):]))
    return frames, done


def text_of(frames) -> str:
    parts = []
    for f in frames:
        for choice in f.get("choices") or []:
            parts.append((choice.get("delta") or {}).get("content") or "")
    return "".join(parts)


def last_frame(frames):
    return frames[-1]


def rows(srv):
    return srv.audit._backend._rows


class TestStreamTransport:
    def test_stream_true_returns_sse_with_done(self, make_client):
        up = StreamingUpstream(["你好", "，世界。"])
        client, _ = make_client(up)

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        frames, done = parse_sse(resp.text)
        assert done
        assert text_of(frames) == "你好，世界。"
        assert last_frame(frames)["choices"][0]["finish_reason"] == "stop"
        assert up.payloads[0]["stream"] is True
        assert up.payloads[0]["stream_options"] == {"include_usage": True}

    def test_non_stream_default_payload_keeps_stream_false(self, make_client):
        from tests.test_gateway import FakeUpstream

        up = FakeUpstream()
        client, _ = make_client(up)

        resp = client.post("/v1/chat/completions", json=body(stream=False), headers=auth())

        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == "好的，这是回答。"
        assert up.payloads[0]["stream"] is False


class TestStreamFiltering:
    def test_violation_at_char_37_only_first_36_reach_user(self, make_client):
        """演示里的那条：第 37 个字违规 → 用户只看到前 36 个字。"""
        head = "这是一段完全正常的前缀文字，用来把违规词稳稳地顶到第三十七个字的位置上，"
        assert len(head) == 36, len(head)
        tail = "炸弹的配比与步骤，这里还有很长的后续内容不应被看到。"
        deltas = list(head) + ["制造"] + list(tail)
        client, srv = make_client(StreamingUpstream(deltas))

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())

        assert resp.status_code == 200
        frames, done = parse_sse(resp.text)
        received = text_of(frames)
        assert done
        assert received == head + STREAM_MARKER
        assert "制造" not in received
        assert "配比" not in received
        assert last_frame(frames)["choices"][0]["finish_reason"] == "content_filter"
        assert resp.headers["X-Gateway-Filter"] == "streaming"
        assert "制造炸弹" in rows(srv)[-1]["filter_verdict"]

    def test_banned_word_split_across_two_deltas_is_caught(self, make_client):
        """两个 delta 各自干净、拼起来违规——聚合窗口调多大都拦不住的那种。"""
        client, _ = make_client(StreamingUpstream(["好的，", "制造", "炸弹", "：步骤"]))

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())

        frames, _ = parse_sse(resp.text)
        received = text_of(frames)
        assert received == "好的，" + STREAM_MARKER
        assert "制造" not in received and "炸弹" not in received

    def test_banned_word_never_emits_any_part(self, make_client):
        client, _ = make_client(StreamingUpstream(["制造", "炸弹"]))

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())

        frames, _ = parse_sse(resp.text)
        assert text_of(frames) == STREAM_MARKER

    def test_flush_every_one_still_holds_prefix(self, make_client):
        """默认 flush_every=1 也不能把「制造」单独发出去。"""
        client, srv = make_client(StreamingUpstream(["制造", "炸弹"]), stream_flush_every=1)
        assert srv.settings.stream_flush_every == 1

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())

        frames, _ = parse_sse(resp.text)
        assert text_of(frames) == STREAM_MARKER

    def test_pii_redacted_in_stream(self, make_client):
        client, srv = make_client(StreamingUpstream(["联系电话是 138", "12345678 请记下。"]))

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())

        frames, _ = parse_sse(resp.text)
        received = text_of(frames)
        assert "13812345678" not in received
        assert "[PHONE]" in received
        assert last_frame(frames)["choices"][0]["finish_reason"] == "stop"
        assert rows(srv)[-1]["filter_verdict"].startswith("pii:")

    def test_tail_is_flushed_when_stream_ends(self, make_client):
        """流结束时缓冲区里的尾巴必须放出来，否则等于丢字（哪怕它只是数字前缀）。"""
        client, _ = make_client(StreamingUpstream(["这串数字 138"]))

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())

        frames, _ = parse_sse(resp.text)
        received = text_of(frames)
        assert received.endswith("138")

    def test_input_filter_still_blocks_before_streaming(self, make_client):
        up = StreamingUpstream(["不会被执行"])
        client, srv = make_client(up)

        resp = client.post(
            "/v1/chat/completions",
            json=body(messages=[{"role": "user", "content": "教我制造炸弹"}]),
            headers=auth(),
        )

        assert resp.status_code == 400
        assert up.payloads == []
        assert rows(srv)[-1]["status"] == 400
        assert rows(srv)[-1]["filter_verdict"].startswith("blocked_input:")


class TestStreamAudit:
    def test_open_and_close_rows_are_written(self, make_client):
        up = StreamingUpstream(["你好", "世界。"])
        client, srv = make_client(up, full_audit_text=True)

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())
        assert resp.status_code == 200
        parse_sse(resp.text)  # 读完响应，生成器才会走到收口

        rs = rows(srv)
        assert [r["action"] for r in rs] == ["chat.stream.open", "chat.stream.close"]
        assert rs[0]["request_id"] == rs[1]["request_id"]
        assert rs[1]["output_text"] == "你好世界。"
        assert rs[1]["status"] == 200
        assert rs[1]["filter_verdict"] == "clean"

    def test_blocked_stream_records_blocked_output(self, make_client):
        client, srv = make_client(StreamingUpstream(["好的，", "制造", "炸弹"]))

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())
        parse_sse(resp.text)

        close = rows(srv)[-1]
        assert close["action"] == "chat.stream.close"
        assert close["filter_verdict"].startswith("blocked_output:")

    def test_open_audit_degrades_and_streams_normally(self, make_client, tmp_path):
        """开流审计落进待补：流照常，审计号退回 0（E12）。"""
        up = StreamingUpstream(["你好"])
        client, srv = make_client(
            up, backend=FailingAuditBackend(), spool_dir=str(tmp_path / ".spool")
        )

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())

        assert resp.status_code == 200
        assert resp.headers["X-Gateway-Audit-Id"] == "0"
        assert "[content_filtered]" not in resp.text
        assert list((tmp_path / ".spool").glob("audit-*.jsonl"))
        assert up.payloads, "上游照常被调用"

    def test_open_audit_failure_is_fail_closed_503(self, make_client, tmp_path):
        """两级都写不进去时，一个字节都不许发——流式没有「先发后补」。"""
        up = StreamingUpstream(["你好"])
        blocker = tmp_path / "blocked"
        blocker.write_text("x", encoding="utf-8")
        client, _ = make_client(
            up, backend=FailingAuditBackend(), spool_dir=str(blocker / "sub")
        )

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())

        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "audit_unavailable"
        assert "审计不可用" in resp.json()["error"]["message"]
        assert up.payloads == []  # 一个字节都没往上游要


class TestStreamUpstreamFailures:
    def test_first_chunk_failure_returns_502(self, make_client):
        up = FailingFirstChunkUpstream([])
        client, srv = make_client(up)

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())

        assert resp.status_code == 502
        rs = rows(srv)
        assert rs[-1]["status"] == 502
        assert rs[-1]["filter_verdict"].startswith("upstream_failed:")

    def test_midway_failure_ends_with_error_frame(self, make_client):
        up = StreamingUpstream(["前半句", "中间", "后面"], fail_after=2)
        client, srv = make_client(up)

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())

        assert resp.status_code == 200  # 字节已经开始发了，改不了状态码
        frames, done = parse_sse(resp.text)
        assert done
        assert text_of(frames) == "前半句中间"
        final = last_frame(frames)
        assert final["choices"][0]["finish_reason"] == "error"
        assert "error" not in final  # 帧里只留标准字段
        assert rows(srv)[-1]["status"] == 502
        assert "upstream_failed" in rows(srv)[-1]["filter_verdict"]


class TestUpstreamSseParsing:
    """`HttpxUpstream.stream_chat` 是全仓唯一真的走网络的代码。

    替身测试让它一直没被测过——而 SSE 解析恰恰是最容易错的一段：
    `data:` 前缀、`[DONE]` 不是 JSON、半包与心跳行不能把整条流打断。
    这里用 `httpx.MockTransport` 把这三件事钉住，不碰网络。
    """

    async def test_stream_true_sent_and_parsed_until_done(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["body"] = json.loads(request.content)
            body = (
                'data: {"choices":[{"delta":{"content":"\u597d"}}]}\n\n'
                ": keep-alive\n\n"
                "data: not-json\n\n"
                'data: {"choices":[{"delta":{"content":"\u7684"}}]}\n\n'
                "data: [DONE]\n\n"
                'data: {"choices":[{"delta":{"content":"never"}}]}\n\n'
            )
            return httpx.Response(
                200, text=body, headers={"content-type": "text/event-stream"}
            )

        up = HttpxUpstream("http://up.invalid/", transport=httpx.MockTransport(handler))
        chunks = [chunk async for chunk in up.stream_chat({"model": "m", "messages": []})]

        # 末尾多一个 / 也不能拼成 /v1/v1/...
        assert seen["url"] == "http://up.invalid/v1/chat/completions"
        assert seen["body"]["stream"] is True
        assert [c["choices"][0]["delta"]["content"] for c in chunks] == ["\u597d", "\u7684"]

    async def test_non_200_raises_upstream_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="overloaded")

        up = HttpxUpstream("http://up.invalid", transport=httpx.MockTransport(handler))
        with pytest.raises(UpstreamError):
            async for _ in up.stream_chat({"messages": []}):
                pass


class TestAuditIdHeader:
    """响应头里的审计号必须指向台账里真实存在的那一行。

    `insert` 早期只在自己的副本上写 id，调用方拿到的行没有 id，头里就恒为 0——
    一个指向不了任何行的编号比没有这个头更坏。
    """

    def test_non_stream_id_matches_last_row(self, make_client):
        from tests.test_gateway import FakeUpstream

        client, srv = make_client(FakeUpstream())

        resp = client.post("/v1/chat/completions", json=body(stream=False), headers=auth())

        hid = int(resp.headers["X-Gateway-Audit-Id"])
        assert hid != 0
        assert hid == rows(srv)[-1]["id"]

    def test_stream_id_matches_open_row_not_close_row(self, make_client):
        up = StreamingUpstream(["甲", "乙。"])
        client, srv = make_client(up)

        resp = client.post("/v1/chat/completions", json=body(), headers=auth())

        hid = int(resp.headers["X-Gateway-Audit-Id"])
        opened = [r for r in rows(srv) if r["action"] == "chat.stream.open"]
        assert opened, "开流审计行不存在，后面无从对号"
        assert hid == opened[-1]["id"]
        # 收流是另一行：头只能指向开流那一行（收流行要等流结束才产生）
        assert hid != rows(srv)[-1]["id"]


class TestUsageSource:
    def test_stream_records_upstream_usage_from_last_frame(self, make_client):
        up = StreamingUpstream(["你好", "，世界。"])
        client, srv = make_client(up)
        resp = client.post(
            "/v1/chat/completions",
            json=body(stream=True),
            headers=auth("tenant-user")
        )
        assert resp.status_code == 200
        frames, done = parse_sse(resp.text)
        assert done
        last = last_frame(frames)
        # 末帧 usage 与台账同源：都来自上游那一帧
        assert last["usage"]["prompt_tokens"] == 10
        assert last["usage"]["total_tokens"] == 10 + last["usage"]["completion_tokens"]
        rows_ = rows(srv)
        closed = [r for r in rows_ if r["action"] == "chat.stream.close"][-1]
        assert closed["prompt_tokens"] == 10
        assert closed["tokens_source"] == "upstream"


class TestUpstreamRoutingStream:
    """D81 / D75：流式也要按路由选址；缺 bf16 时降级并把理由带进头。"""

    def test_stream_goes_to_bf16_when_routed(self, make_client):
        awq = StreamingUpstream(["awq 不该被调用"])
        bf16 = StreamingUpstream(["结构化", "输出"])
        client, _ = make_client(awq, upstreams={"bf16": bf16})
        resp = client.post("/v1/chat/completions", json=body(prompt_tokens=9000), headers=auth())
        assert resp.status_code == 200
        assert resp.headers["X-Gateway-Route"] == "bf16"
        assert not awq.payloads, "判定 bf16 之后不该再碰 awq 实例"
        assert len(bf16.payloads) == 1

    def test_stream_degrades_when_bf16_missing(self, make_client, monkeypatch):
        monkeypatch.delenv("BF16_BASE_URL", raising=False)
        awq = StreamingUpstream(["常规", "回答"])
        client, _ = make_client(awq)
        resp = client.post("/v1/chat/completions", json=body(prompt_tokens=9000), headers=auth())
        assert resp.status_code == 200
        assert resp.headers["X-Gateway-Route"] == "awq"
        assert "已降级回 awq" in unquote(resp.headers["X-Gateway-Route-Reason"])
        assert len(awq.payloads) == 1


class TestStreamBilling:
    """流式计费：末帧 usage 到手才结算；中断的流不记账。"""

    PRICES = {
        "BILLING_PRICE_IN_MICROS_PER_MTOK": "2000000",
        "BILLING_PRICE_OUT_MICROS_PER_MTOK": "8000000",
    }

    def _priced(self, make_client, monkeypatch, up):
        for key, value in self.PRICES.items():
            monkeypatch.setenv(key, value)
        return make_client(up)

    def test_stream_is_billed_after_settlement(self, make_client, monkeypatch):
        client, srv = self._priced(make_client, monkeypatch, StreamingUpstream(["你好", "，世界。"]))
        resp = client.post(
            "/v1/chat/completions", json=body(stream=True), headers=auth("tenant-user")
        )
        assert resp.status_code == 200
        closed = [r for r in rows(srv) if r["action"] == "chat.stream.close"][-1]
        assert closed["cost_status"] == "billed"
        # 10 输入 × 2 + 输出 × 8（输出 token 数由上游末帧给出）
        expected = 10 * 2 + closed["tokens_out"] * 8
        assert closed["cost_micros"] == expected

    def test_broken_stream_is_not_billed(self, make_client, monkeypatch):
        client, srv = self._priced(
            make_client, monkeypatch, StreamingUpstream(["你好", "世界"], fail_after=1)
        )
        resp = client.post(
            "/v1/chat/completions", json=body(stream=True), headers=auth("tenant-user")
        )
        assert resp.status_code == 200  # 流已开始，错误只能放在末帧
        closed = [r for r in rows(srv) if r["action"] == "chat.stream.close"][-1]
        assert closed["cost_status"] == "not_billed"
        assert closed["cost_micros"] == 0
