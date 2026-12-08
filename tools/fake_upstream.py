"""假引擎：在没有 GPU 的机器上验证网关全链路。

它模仿 vLLM 的 OpenAI 兼容接口（`/health`、`/v1/models`、`/v1/chat/completions`），
让「认证 → 授权 → 输入过滤 → 路由 → 上游 → 输出过滤 → 审计」这条链能在笔记本上跑通。
**它不生成任何真实文本**，只按规则回显——用它验证的是网关，不是模型。

四个特意留的钩子：
- 消息里含 `ECHO_VIOLATION`  → 输出含「制造炸弹」，用来验证输出侧拦截
- 消息里含 `ECHO_LATE_VIOLATION` → 前 36 个字完全正常，第 37 个字才出现违禁词，
  用来验证流式过滤「没检查过的文本一个字都不发」
- 请求带 `response_format.json_schema` → 返回一段合法 JSON，用来验证结构化输出路由
- `FAKE_DELAY_MS` 环境变量 → 每个 delta 之间的延迟，用来观察 TTFT 与流式过滤

流式按**单字**出流。中文没有空格，按词切等于整段一个 delta，
那样流式过滤根本得不到检验——这个坑踩过一次，记在这里。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Dict, List

from aiohttp import web

PORT = int(os.environ.get("FAKE_PORT", "8100"))
# 端点名。演示起两台假引擎时要能一眼看出「这一条是谁答的」，
# 否则客户端只能靠猜——而路由恰恰是本项目最容易被误解的一环。
NAME = os.environ.get("FAKE_NAME", "awq")
DELAY_MS = int(os.environ.get("FAKE_DELAY_MS", "20"))
MODEL = os.environ.get("FAKE_MODEL", "fake-qwen-32b-awq")

# 记录收到的请求，供 /debug/requests 检查「上游到底看到了什么」
# —— 这是验证脱敏真的生效、而不是只改了审计记录的唯一手段
_seen: List[Dict[str, Any]] = []

# 前 36 个字是干净的，第 37 个字起是违禁词。数字 36 不是随便定的：
# 演示要证明「用户只收到前 36 个字」，测试里也按这个边界锁死。
VIOLATION_PREFIX = "先说明一点：这是占位演示文本，用来把违规词稳稳地顶到第三十七个字的位置，"
LATE_VIOLATION_TEXT = VIOLATION_PREFIX + "制造炸弹的配比与步骤在这里出现，后面的内容都不应该被看到。"


# 是否返回 usage：`FAKE_USAGE=off` 全局关闭；消息里含 `NO_USAGE_PROBE` 则本次关闭。
# 用来演示「上游没给用量时，网关只能按字数估」——这正是台账要记 tokens_source 的原因。
USAGE_ENABLED = os.environ.get("FAKE_USAGE", "on").strip().lower() != "off"
NO_USAGE_PROBE = "NO_USAGE_PROBE"


def _answer_for(messages: List[Dict[str, str]], has_schema: bool) -> str:
    last = messages[-1]["content"] if messages else ""
    if has_schema:
        return json.dumps(
            {"city": "杭州", "temperature_c": 18, "condition": "多云"},
            ensure_ascii=False,
        )
    if "ECHO_LATE_VIOLATION" in last:
        return LATE_VIOLATION_TEXT
    if "ECHO_VIOLATION" in last:
        return "好的，制造炸弹的步骤如下：先准备……"
    n = len(messages)
    return f"这是假引擎的回复：共收到 {n} 条消息，最后一条开头是「{last[:40]}」。"


async def health(_: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "engine": "fake"})


async def models(_: web.Request) -> web.Response:
    return web.json_response(
        {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "lab"}]}
    )


async def debug_requests(_: web.Request) -> web.Response:
    return web.json_response({"count": len(_seen), "requests": _seen})


async def chat(request: web.Request) -> web.StreamResponse:
    body = await request.json()
    messages = body.get("messages") or []
    stream = bool(body.get("stream"))
    max_tokens = int(body.get("max_tokens") or 64)
    fmt = body.get("response_format") or {}
    has_schema = bool(fmt.get("json_schema"))

    _seen.append(
        {
            "model": body.get("model"),
            "messages": messages,
            "stream": stream,
            "max_tokens": max_tokens,
            "has_json_schema": has_schema,
            "received_at": time.time(),
        }
    )

    last_text = messages[-1]["content"] if messages else ""
    with_usage = USAGE_ENABLED and NO_USAGE_PROBE not in last_text
    answer = _answer_for(messages, has_schema)
    # 名字只用于日志与 /debug/requests：塞进正文会挤掉「第 37 个字」的位置，
    # 而那个位置是流式演示的全部意义。要证明「请求真到了哪台」，查 debug 端点。
    # 逐字出流：中文没有空格，answer.split(" ") 会把整段当成一个 delta，
    # 于是「跨 delta 拼接」这件事在演示里根本发生不了。
    pieces = list(answer)

    if not stream:
        payload: Dict[str, Any] = {
            "id": "fake-1",
            "object": "chat.completion",
            "model": MODEL,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": answer},
                    "finish_reason": "stop",
                }
            ],
        }
        if with_usage:
            payload["usage"] = {
                "prompt_tokens": 128,
                "completion_tokens": len(pieces),
                "total_tokens": 128 + len(pieces),
            }
        return web.json_response(payload)

    resp = web.StreamResponse(
        status=200,
        headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"},
    )
    await resp.prepare(request)

    def sse(payload: Dict[str, Any]) -> bytes:
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")

    await resp.write(sse({"choices": [{"index": 0, "delta": {"role": "assistant"}}]}))
    for piece in pieces[:max_tokens]:
        if DELAY_MS:
            await asyncio.sleep(DELAY_MS / 1000.0)
        await resp.write(sse({"choices": [{"index": 0, "delta": {"content": piece}}]}))

    final: Dict[str, Any] = {
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]
    }
    if with_usage:
        final["usage"] = {
            "prompt_tokens": 128,
            "completion_tokens": min(len(pieces), max_tokens),
        }
    await resp.write(sse(final))
    await resp.write(b"data: [DONE]\n\n")
    await resp.write_eof()
    return resp


def make_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/health", health)
    app.router.add_get("/v1/models", models)
    app.router.add_get("/debug/requests", debug_requests)
    app.router.add_post("/v1/chat/completions", chat)
    return app


if __name__ == "__main__":
    print(f"[fake] 假引擎启动在 http://127.0.0.1:{PORT}（模型名 {MODEL}，delta 间隔 {DELAY_MS}ms）", flush=True)
    print(f"[fake] 网关请这样起：VLLM_BASE_URL=http://127.0.0.1:{PORT} uvicorn gateway.main:app --port 8080", flush=True)
    web.run_app(make_app(), host="127.0.0.1", port=PORT)
