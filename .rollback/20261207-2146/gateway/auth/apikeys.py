"""X-API-Key 通道：给非交互客户端用的长期凭证。

为什么除了 JWT 还要第二把钥匙：JWT 要求客户端先 `POST /v1/auth/token` 换票，
再把票塞进 `Authorization: Bearer`。这对浏览器和交互式调用是合适的——票有
15 分钟寿命，泄了也只是一段时间。但批量脚本每天跑一次还要先拿口令换票，等于
把「服务账号口令」搬进了流水线：口令进了 cron 日志、进了 CI 变量、进了同事的
shell history，而换出来的票反而没人管。

API Key 的交换更直接：客户端出示 `X-API-Key`，服务端在同一请求里认出它是谁。
代价是这把钥匙**不会自己过期**——所以它只在受控环境里发（内网、单租户、可轮换
的环境变量），并且必须能独立吊销。这是这个通道的优点，也是它的风险，README
的已知缺口写着这件事，别把它当成「JWT 的更省事版本」。

两条通道的判定顺序在 `gateway/main.py::current_claims`：带了 `Authorization`
就只按 Bearer 判，**不向 X-API-Key 回落**。原因写在那个函数里。
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from typing import Dict

__all__ = [
    "ApiKeyError",
    "ApiKeyPrincipal",
    "parse_keys",
    "resolve",
    "key_id",
]


class ApiKeyError(Exception):
    """钥匙不被接受。消息可以给最终用户看，但不得包含钥匙本身。"""


@dataclass(frozen=True, slots=True)
class ApiKeyPrincipal:
    """一把钥匙背后的身份：谁（sub）、什么角色（role）、哪一把（key_id）。"""

    sub: str
    role: str
    key_id: str


def key_id(key: str) -> str:
    """钥匙的稳定短标识，用来在日志/审计里指认「是哪一把」。

    取哈希前缀而不是钥匙本身：日志、错误体、截图都会外流，钥匙不能跟着走。
    同一把钥匙在任意机器上算出同样的 id，换机器不影响排查。
    """
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return f"kid-{digest[:8]}"


def parse_keys(spec: str) -> Dict[str, ApiKeyPrincipal]:
    """把 `key:subject:role,key2:subject2:role2` 解析成「钥匙 → 身份」映射。

    配置错一律在装配期抛 ValueError：如果留到第一次请求才 401，
    运维看到的是「客户端钥匙不对」，而不是「服务端配置写错了」。

    错误消息里不回显钥匙——只报第几段、缺了哪部分。
    """
    text = (spec or "").strip()
    if not text:
        return {}
    out: Dict[str, ApiKeyPrincipal] = {}
    for index, chunk in enumerate(text.split(","), 1):
        entry = chunk.strip()
        if not entry:
            continue
        parts = [part.strip() for part in entry.split(":")]
        if len(parts) != 3:
            raise ValueError(
                f"API_KEYS 第 {index} 段不是 key:subject:role 三段式"
                "（钥匙里不允许出现冒号，否则无法与分隔符区分）"
            )
        key, sub, role = parts
        if not key or not sub or not role:
            raise ValueError(f"API_KEYS 第 {index} 段有空字段：key / subject / role 都不能省")
        if key in out:
            raise ValueError(f"API_KEYS 第 {index} 段的钥匙与前面重复（轮换时先删旧值）")
        out[key] = ApiKeyPrincipal(sub=sub, role=role, key_id=key_id(key))
    return out


def resolve(keys: Dict[str, ApiKeyPrincipal], presented: str) -> ApiKeyPrincipal:
    """在配置的钥匙里找出示的那一把；找不到抛 ApiKeyError。

    比较用 `hmac.compare_digest` 且**整表比完再返回**：提前 return 会让
    「钥匙排在第一位」比「排在最后一位」快一点点，听着无所谓，但这类时序差
    正是能用来做枚举的信号——实验环境也照正式习惯写。
    """
    if not keys:
        raise ApiKeyError("服务端没有配置任何 X-API-Key：请改用 Bearer 令牌，或让运维补上 API_KEYS")
    candidate = (presented or "").strip()
    if not candidate:
        raise ApiKeyError("X-API-Key 为空：要么带上是哪把钥匙，要么别带这个头")
    matched: ApiKeyPrincipal | None = None
    for key, principal in keys.items():
        if hmac.compare_digest(key, candidate):
            matched = principal
    if matched is None:
        raise ApiKeyError("X-API-Key 不被接受：可能是轮换前的旧钥匙，或抄错了")
    return matched
