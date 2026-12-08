"""aiohttp 流式压测客户端。

关键设计：
- 计时从 post 开始到「第一个内容 delta」，role-only 首帧不计（否则 TTFT 被提前）
- `ignore_eos=true` 强制生成满 max_tokens，否则模型早停会让 tokens_out 不可控、吞吐不可比
- 断流（无 [DONE] 且残留半包）不判失败，但打 `truncated` 标记：已收到的 token 是有效观测
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import aiohttp

from bench.client.models import RequestResult
from bench.client.sse import SSEParser
from bench.profiles.base import RequestSpec

# 约 1 token/词的填充文本，用于把 prompt_tokens 映射成真实字符串。
FILLER_UNIT = " word"
# 共享前缀用固定文本，保证跨请求逐字节相同 —— prefix cache 才能命中。
SHARED_UNIT = " system"


@dataclass(slots=True)
class ClientConfig:
    base_url: str
    model: str
    api_key: str = ""
    timeout_s: float = 120.0
    path: str = "/v1/chat/completions"

    @property
    def url(self) -> str:
        return self.base_url.rstrip("/") + self.path


def build_messages(spec: RequestSpec) -> List[Dict[str, str]]:
    """把 token 形状翻译成 messages；shared_prefix 段落逐字节一致。"""
    messages: List[Dict[str, str]] = []
    prefix = spec.shared_prefix_tokens
    if prefix:
        messages.append({"role": "system", "content": SHARED_UNIT * prefix})
    body = max(spec.prompt_tokens - prefix, 1)
    messages.append({"role": "user", "content": FILLER_UNIT * body})
    return messages


def _content_of(data: str) -> str:
    """从 chat.completion.chunk 里取 content；任何格式异常都当作无内容，不抛。"""
    try:
        obj = json.loads(data)
    except (ValueError, TypeError):
        return ""
    choices = obj.get("choices") or []
    if not choices:
        return ""
    delta = choices[0].get("delta") or {}
    content = delta.get("content")
    return content if isinstance(content, str) else ""


class StreamClient:
    def __init__(self, cfg: ClientConfig) -> None:
        self.cfg = cfg
        self._session: Optional[aiohttp.ClientSession] = None

    async def start(self) -> None:
        timeout = aiohttp.ClientTimeout(total=self.cfg.timeout_s)
        headers = {"Accept": "text/event-stream"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        self._session = aiohttp.ClientSession(timeout=timeout, headers=headers)

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def __aenter__(self) -> "StreamClient":
        await self.start()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    def _payload(self, spec: RequestSpec, extra_body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": self.cfg.model,
            "messages": build_messages(spec),
            "max_tokens": spec.max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
            # 压测专用：禁用早停，保证每个请求都生成满 max_tokens
            "ignore_eos": True,
            "temperature": 0.0,
        }
        if extra_body:
            payload.update(extra_body)
        return payload

    async def one(
        self,
        spec: RequestSpec,
        *,
        label: str = "",
        extra_body: Optional[Dict[str, Any]] = None,
    ) -> RequestResult:
        if self._session is None:
            await self.start()
        assert self._session is not None

        payload = self._payload(spec, extra_body)
        parser = SSEParser()
        stamps: List[float] = []
        truncated = False
        saw_done = False
        usage: Dict[str, Any] = {}
        t0 = time.perf_counter()

        try:
            async with self._session.post(self.cfg.url, json=payload) as resp:
                status = resp.status
                if status != 200:
                    body = await resp.text()
                    return RequestResult(
                        ttft_ms=0.0,
                        itl_ms=0.0,
                        tokens_out=0,
                        status=status,
                        error=f"HTTP {status}: {body[:200]}",
                        label=label,
                    )

                async for raw in resp.content.iter_any():
                    for data in parser.feed(raw.decode("utf-8", errors="replace")):
                        if data.strip() == "[DONE]":
                            saw_done = True
                            continue
                        if not data.strip():
                            continue
                        content = _content_of(data)
                        if content:
                            stamps.append(time.perf_counter())
                        else:
                            body_usage = _usage_of(data)
                            if body_usage:
                                usage = body_usage

        except (asyncio.TimeoutError, TimeoutError):
            return RequestResult(
                ttft_ms=0.0, itl_ms=0.0, tokens_out=0, status=0,
                error=f"timeout after {self.cfg.timeout_s}s", label=label,
            )
        except aiohttp.ClientError as exc:
            return RequestResult(
                ttft_ms=0.0, itl_ms=0.0, tokens_out=0, status=0,
                error=f"{type(exc).__name__}: {exc}", label=label,
            )

        if not saw_done and parser.buffered:
            truncated = True

        n = len(stamps)
        if n == 0:
            ttft = (time.perf_counter() - t0) * 1000
            itl = 0.0
        else:
            ttft = (stamps[0] - t0) * 1000
            itl = (stamps[-1] - stamps[0]) / (n - 1) * 1000 if n > 1 else 0.0

        return RequestResult(
            ttft_ms=ttft,
            itl_ms=itl,
            tokens_out=n,
            status=200,
            label=label,
            extra={"truncated": truncated, "usage": usage},
        )


def _usage_of(data: str) -> Dict[str, Any]:
    try:
        obj = json.loads(data)
    except (ValueError, TypeError):
        return {}
    usage = obj.get("usage")
    return usage if isinstance(usage, dict) else {}
