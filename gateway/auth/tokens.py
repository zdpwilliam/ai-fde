"""自签 JWT（HS256）。

为什么不引 PyJWT：本项目要求完全离线可跑（E8 不出域），而且实验报告需要讲清
「签名在前、解析在后」的顺序——自己写一遍比调库更容易讲透。
结构：base64url(header).base64url(payload).base64url(HMAC-SHA256(前两段))
"""

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass

__all__ = ["Claims", "TokenError", "issue_token", "decode_token"]


class TokenError(Exception):
    """令牌无效。消息可以给最终用户看，但不得包含密钥材料。"""


@dataclass(frozen=True, slots=True)
class Claims:
    sub: str
    role: str
    exp: int
    iat: int
    # 凭证来源（jwt / api_key）。审计与排查要能分清「票」还是「钥匙」：
    # 一把不设过期的钥匙出了事，日志里若和 15 分钟的票长得一样，就查不下去了。
    via: str = "jwt"

    @property
    def expired(self) -> bool:
        # exp <= 0 表示「不按时间过期」，API Key 走这条分支：它靠运维轮换，
        # 不靠时钟。0 不是「1970 年就已过期」。
        if self.exp <= 0:
            return False
        return int(time.time()) >= self.exp


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(secret: str, signing_input: str) -> str:
    mac = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return _b64e(mac)


_HEADER = _b64e(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())


def issue_token(secret: str, *, sub: str, role: str, ttl_s: int = 900) -> str:
    """签发访问令牌。ttl_s 取负值即为「已过期」，测试与故障注入会用。"""
    now = int(time.time())
    payload = {"sub": sub, "role": role, "iat": now, "exp": now + int(ttl_s)}
    body = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    signing_input = f"{_HEADER}.{body}"
    return f"{signing_input}.{_sign(secret, signing_input)}"


def decode_token(secret: str, token: str) -> Claims:
    """先验签、后解析。顺序反了就等于把 role 交给攻击者填。"""
    parts = token.split(".")
    if len(parts) != 3:
        raise TokenError("令牌格式错误：应为三段 base64url")
    head, body, sig = parts
    expected = _sign(secret, f"{head}.{body}")
    # compare_digest 而非 ==：避免时序侧信道。实验环境也照正式习惯写。
    if not hmac.compare_digest(expected, sig):
        raise TokenError("签名不匹配：令牌被篡改或密钥不对")
    try:
        payload = json.loads(_b64d(body))
        claims = Claims(
            sub=str(payload["sub"]),
            role=str(payload["role"]),
            exp=int(payload["exp"]),
            iat=int(payload.get("iat", 0)),
        )
    except Exception as exc:  # noqa: BLE001 - 任何解析失败都归为令牌无效
        raise TokenError(f"令牌载荷无法解析：{exc}") from exc
    if claims.expired:
        raise TokenError(f"令牌已过期（exp={claims.exp}）")
    return claims
