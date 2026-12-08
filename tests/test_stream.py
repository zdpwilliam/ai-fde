"""T3-c: 真实 HTTP 流式客户端（本地 aiohttp 服务，不碰 GPU、不出网）。

覆盖计划点名的 review focus「半包断流」：
服务端把事件切碎、并在中途断连接，客户端必须
① 正确处理半包 ② 只在拿到内容 delta 时计 token ③ 断流不抛异常而是落 truncated 标记。
"""
import asyncio
import json

import pytest
from aiohttp import web

from bench.client.stream import ClientConfig, StreamClient
from bench.profiles.base import RequestSpec


@pytest.fixture
async def serve():
    """起一个本地 SSE 服务，返回 base_url。"""
    runners = []

    async def _serve(handler):
        app = web.Application()
        app.router.add_post("/v1/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        runners.append(runner)
        host, port = runner.addresses[0][:2]
        return f"http://{host}:{port}"

    yield _serve
    for r in runners:
        await r.cleanup()


def sse(obj) -> bytes:
    return f"data: {json.dumps(obj)}\n\n".encode()


def delta(content: str) -> dict:
    return {"choices": [{"delta": {"content": content}}]}


@pytest.fixture
async def client_factory():
    made = []

    async def _make(base_url, **kw):
        cfg = ClientConfig(base_url=base_url, model="test-model", **kw)
        c = StreamClient(cfg)
        await c.start()
        made.append(c)
        return c

    yield _make
    for c in made:
        await c.close()


class TestHappyPath:
    async def test_counts_content_deltas(self, serve, client_factory):
        async def handler(request):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            for ch in ["你", "好", "。"]:
                await resp.write(sse(delta(ch)))
                await asyncio.sleep(0.01)
            await resp.write(b"data: [DONE]\n\n")
            return resp

        client = await client_factory(await serve(handler))
        r = await client.one(RequestSpec(prompt_tokens=32, max_tokens=3))

        assert r.ok
        assert r.tokens_out == 3
        assert r.status == 200
        assert r.ttft_ms > 0
        assert not r.extra.get("truncated", False)

    async def test_ttft_reflects_first_token_delay(self, serve, client_factory):
        async def handler(request):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            await asyncio.sleep(0.15)
            await resp.write(sse(delta("x")))
            await resp.write(b"data: [DONE]\n\n")
            return resp

        client = await client_factory(await serve(handler))
        r = await client.one(RequestSpec(prompt_tokens=32, max_tokens=1))
        assert 140 <= r.ttft_ms <= 600

    async def test_itl_is_mean_gap_between_tokens(self, serve, client_factory):
        async def handler(request):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            for _ in range(5):
                await resp.write(sse(delta("x")))
                await asyncio.sleep(0.02)
            await resp.write(b"data: [DONE]\n\n")
            return resp

        client = await client_factory(await serve(handler))
        r = await client.one(RequestSpec(prompt_tokens=32, max_tokens=5))
        assert r.tokens_out == 5
        assert 10 <= r.itl_ms <= 200

    async def test_payload_carries_bench_controls(self, serve, client_factory):
        seen = {}

        async def handler(request):
            seen.update(await request.json())
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            await resp.write(sse(delta("x")))
            await resp.write(b"data: [DONE]\n\n")
            return resp

        client = await client_factory(await serve(handler))
        await client.one(RequestSpec(prompt_tokens=64, max_tokens=7))

        assert seen["model"] == "test-model"
        assert seen["max_tokens"] == 7
        assert seen["stream"] is True
        assert seen["ignore_eos"] is True, "压测必须禁用早停，否则 tokens_out 不可控"


class TestHalfPacket:
    async def test_event_split_across_writes(self, serve, client_factory):
        """服务端把一条事件拆成两次 write —— 真实 TCP 分片的样子。"""

        async def handler(request):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            payload = f"data: {json.dumps(delta('你'))}\n\n"
            half = len(payload) // 2
            await resp.write(payload[:half].encode())
            await asyncio.sleep(0.02)
            await resp.write(payload[half:].encode())
            await resp.write(b"data: [DONE]\n\n")
            return resp

        client = await client_factory(await serve(handler))
        r = await client.one(RequestSpec(prompt_tokens=16, max_tokens=1))
        assert r.ok and r.tokens_out == 1

    async def test_truncated_stream_keeps_received_tokens(self, serve, client_factory):
        """服务端吐 2 个 token 后直接断开（无 [DONE]、残包无换行）。"""

        async def handler(request):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            await resp.write(sse(delta("a")))
            await resp.write(sse(delta("b")))
            await resp.write(b'data: {"choices":[{"delta":{"cont')  # 半包，永不补完
            return resp

        client = await client_factory(await serve(handler))
        r = await client.one(RequestSpec(prompt_tokens=16, max_tokens=8))

        assert r.tokens_out == 2, "只应计完整事件"
        assert r.extra.get("truncated") is True
        assert r.ok, "已收到的 token 是有效数据，不该判整体失败"


class TestFailures:
    async def test_http_500_is_not_ok(self, serve, client_factory):
        async def handler(request):
            return web.Response(status=500, text="boom")

        client = await client_factory(await serve(handler))
        r = await client.one(RequestSpec(prompt_tokens=16, max_tokens=4))
        assert not r.ok
        assert r.status == 500
        assert "boom" in (r.error or "")

    async def test_timeout_recorded_as_error(self, serve, client_factory):
        async def handler(request):
            await asyncio.sleep(2)
            return web.Response(text="late")

        client = await client_factory(await serve(handler), timeout_s=0.2)
        r = await client.one(RequestSpec(prompt_tokens=16, max_tokens=4))
        assert not r.ok
        assert "timeout" in (r.error or "").lower()

    async def test_connection_refused_recorded_as_error(self, client_factory):
        # 端口 1 上不会有服务
        client = await client_factory("http://127.0.0.1:1", timeout_s=0.5)
        r = await client.one(RequestSpec(prompt_tokens=16, max_tokens=4))
        assert not r.ok and r.error

    async def test_empty_content_deltas_do_not_count_as_tokens(self, serve, client_factory):
        """role-only 的首帧不算 token，否则 TTFT 会被提前。"""

        async def handler(request):
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            await resp.write(sse({"choices": [{"delta": {"role": "assistant"}}]}))
            await asyncio.sleep(0.1)
            await resp.write(sse(delta("x")))
            await resp.write(b"data: [DONE]\n\n")
            return resp

        client = await client_factory(await serve(handler))
        r = await client.one(RequestSpec(prompt_tokens=16, max_tokens=1))
        assert r.tokens_out == 1
        assert r.ttft_ms >= 90, "TTFT 应从第一个内容 token 开始计"
