"""对外契约：OpenAI 兼容形状的唯一出口。

这里只做「形状」的一件事——把网关内部的三个事实（路由决策、过滤判定、
审计行号）翻译成 OpenAI 兼容的响应体 / 流式帧 / 错误体 / 响应头。
不 import fastapi，不碰网络、不碰审计：契约要能脱离服务被单测，
形状漂移才会在成本最低的地方被抓住，而不是等压测或线上客户端报错。

口径（决策台账 E10）：**形状兼容、策略自持**。请求/响应的字段名与嵌套
与 OpenAI 一致，但过滤、路由、审计都在网关内完成，不是透传上游。
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional
from urllib.parse import quote

# ---------------------------------------------------------------- 对象与常量

OBJECT_CHAT = "chat.completion"
OBJECT_CHUNK = "chat.completion.chunk"

ROLE_ASSISTANT = "assistant"

# 终止原因：只发 OpenAI 的枚举值。网关自己的判定差异（输入被拦、审计失败）
# 走错误体与响应头，不另造 finish_reason，否则客户端 switch 会漏分支。
FINISH_STOP = "stop"
FINISH_LENGTH = "length"
FINISH_CONTENT_FILTER = "content_filter"
FINISH_ERROR = "error"

# 响应头：只放「一条响应一句话」的元数据，正文里不再重复。
HEADER_ROUTE = "X-Gateway-Route"
HEADER_FILTER = "X-Gateway-Filter"
HEADER_AUDIT_ID = "X-Gateway-Audit-Id"
# 为什么走这条路由（D78）：与过滤头同层，客户端可见，不进响应体。
HEADER_ROUTE_REASON = "X-Gateway-Route-Reason"

# 额度六头：两维度 x 上限/剩余/重置。只以响应头承载（决策台账 D35/D50），
# 进正文会让「标准客户端能否解析」取决于我们自己的方言。
HEADER_REQ_LIMIT = "X-RateLimit-Limit"
HEADER_REQ_REMAINING = "X-RateLimit-Remaining"
HEADER_REQ_RESET = "X-RateLimit-Reset"
HEADER_TOKEN_LIMIT = "X-Token-Quota-Limit"
HEADER_TOKEN_REMAINING = "X-Token-Quota-Remaining"
HEADER_TOKEN_RESET = "X-Token-Quota-Reset"

# 超额退避建议：只出现在 429 响应头，取最早一笔事件出窗的剩余秒数（>=1）。
RETRY_AFTER_HEADER = "Retry-After"

# 头值里可能出现禁词原文（中文），而 HTTP 头只能是 latin-1。
# 统一做 percent-encoding：客户端 quote 一次即可还原，审计台账里仍是明文。
_HEADER_SAFE = ":;,_-"

# 流式响应的 X-Gateway-Filter 在首字节下发时还无法确定终态：
# 判定要等流结束才知道，所以头里给这个显式占位值，
# 终态以收流审计行与末帧 finish_reason 为准。
FILTER_STREAMING = "streaming"

# ---------------------------------------------------------------- 错误分类

TYPE_INVALID_REQUEST = "invalid_request_error"
TYPE_AUTHENTICATION = "authentication_error"
TYPE_PERMISSION = "permission_error"
TYPE_SERVER = "server_error"
TYPE_RATE_LIMIT = "rate_limit_error"

CODE_INVALID_REQUEST = "invalid_request"
CODE_CONTENT_FILTERED_INPUT = "content_filtered_input"
CODE_UNAUTHORIZED = "unauthorized"
CODE_PERMISSION_DENIED = "permission_denied"
CODE_UPSTREAM_ERROR = "upstream_error"
CODE_AUDIT_UNAVAILABLE = "audit_unavailable"
CODE_RATE_LIMIT_EXCEEDED = "rate_limit_exceeded"
CODE_TOKEN_QUOTA_EXCEEDED = "token_quota_exceeded"
CODE_SERVER_ERROR = "server_error"

# OpenAI 的 type 是闭集，code 是项目自有短码：客户端按 type 分大类，
# 按 code 做细分支，两者互不替代。
_CODE_TYPES: Dict[str, str] = {
    CODE_INVALID_REQUEST: TYPE_INVALID_REQUEST,
    CODE_CONTENT_FILTERED_INPUT: TYPE_INVALID_REQUEST,
    CODE_UNAUTHORIZED: TYPE_AUTHENTICATION,
    CODE_PERMISSION_DENIED: TYPE_PERMISSION,
    CODE_UPSTREAM_ERROR: TYPE_SERVER,
    CODE_AUDIT_UNAVAILABLE: TYPE_SERVER,
    CODE_RATE_LIMIT_EXCEEDED: TYPE_RATE_LIMIT,
    CODE_TOKEN_QUOTA_EXCEEDED: TYPE_RATE_LIMIT,
    CODE_SERVER_ERROR: TYPE_SERVER,
}

# HTTP 状态 -> 默认错误码。用于没有显式给码的抛出点（认证、路由、审计等），
# 保证「所有端点的错误体是同一个形状」这条承诺没有例外。
_STATUS_CODES: Dict[int, str] = {
    400: CODE_INVALID_REQUEST,
    401: CODE_UNAUTHORIZED,
    403: CODE_PERMISSION_DENIED,
    404: CODE_INVALID_REQUEST,
    409: CODE_INVALID_REQUEST,
    422: CODE_INVALID_REQUEST,
    429: CODE_RATE_LIMIT_EXCEEDED,
    500: CODE_SERVER_ERROR,
    502: CODE_UPSTREAM_ERROR,
    503: CODE_AUDIT_UNAVAILABLE,
    504: CODE_UPSTREAM_ERROR,
}

# ---------------------------------------------------------------- 成功形状


def usage(*, prompt_tokens: int, completion_tokens: int) -> Dict[str, int]:
    """用量对象。total 恒等于两者之和——客户端会用 total 做配额，不能缺。"""
    prompt = int(prompt_tokens)
    completion = int(completion_tokens)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def chat_completion(
    *,
    response_id: str,
    created: int,
    model: str,
    content: str,
    prompt_tokens: int,
    completion_tokens: int,
    finish_reason: str = FINISH_STOP,
) -> Dict[str, Any]:
    """非流式响应体。

    路由、过滤判定、审计行号一个都不进来：它们各有归处（响应头 / 审计台账），
    塞进正文会让「标准客户端能否解析」取决于我们自己的方言。
    """
    return {
        "id": response_id,
        "object": OBJECT_CHAT,
        "created": int(created),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": ROLE_ASSISTANT, "content": content},
                "finish_reason": finish_reason,
            }
        ],
        "usage": usage(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens),
    }


def chat_chunk(
    *,
    response_id: str,
    created: int,
    model: str,
    content: str = "",
    finish_reason: Optional[str] = None,
    chunk_usage: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """流式单帧。空 content 时不发 delta.content（与 OpenAI 的收尾帧一致）。"""
    delta: Dict[str, str] = {}
    if content:
        delta["content"] = content
    payload: Dict[str, Any] = {
        "id": response_id,
        "object": OBJECT_CHUNK,
        "created": int(created),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if chunk_usage is not None:
        payload["usage"] = chunk_usage
    return payload


SSE_DONE = b"data: [DONE]\n\n"


def sse_frame(payload: Dict[str, Any]) -> bytes:
    """一帧 SSE。序列化失败属于编程错误，直接抛出而不是发半帧。"""
    return ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")


# ---------------------------------------------------------------- 响应头


def headers(
    *,
    route: Optional[str] = None,
    route_reason: Optional[str] = None,
    filter_note: Optional[str] = None,
    audit_id: Optional[int] = None,
    quota: Optional[Any] = None,
) -> Dict[str, str]:
    """把内部事实放进响应头。缺哪项就不发哪项，不编造占位值。

    判定串里的禁词原文按 UTF-8 percent-encoding 处理——HTTP 头装不下中文，
    与其在这里丢字，不如给出可逆编码。
    """
    out: Dict[str, str] = {}
    if route:
        out[HEADER_ROUTE] = route
    if route_reason:
        # 理由是中文明句，与判定串同一套可逆编码。
        out[HEADER_ROUTE_REASON] = quote(route_reason, safe=_HEADER_SAFE)
    if filter_note:
        out[HEADER_FILTER] = quote(filter_note, safe=_HEADER_SAFE)
    if audit_id is not None:
        out[HEADER_AUDIT_ID] = str(int(audit_id))
    if quota is not None:
        out[HEADER_REQ_LIMIT] = str(int(quota.req_limit))
        out[HEADER_REQ_REMAINING] = str(int(quota.req_remaining))
        out[HEADER_REQ_RESET] = str(int(quota.req_reset))
        out[HEADER_TOKEN_LIMIT] = str(int(quota.token_limit))
        out[HEADER_TOKEN_REMAINING] = str(int(quota.token_remaining))
        out[HEADER_TOKEN_RESET] = str(int(quota.token_reset))
    return out


# ---------------------------------------------------------------- 错误形状


def code_for_status(status_code: int) -> str:
    return _STATUS_CODES.get(int(status_code), CODE_SERVER_ERROR)


def error_body(
    *,
    code: str,
    message: str,
    param: Optional[str] = None,
    error_type: Optional[str] = None,
) -> Dict[str, Any]:
    """OpenAI 错误体。四个键恒在，`param` 无指向时显式 null。"""
    return {
        "error": {
            "message": message,
            "type": error_type or _CODE_TYPES.get(code, TYPE_SERVER),
            "code": code,
            "param": param,
        }
    }
