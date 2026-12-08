"""私有化推理网关。

职责链（顺序不能换）：
   认证 → 授权 → 输入过滤 → 路由 → 上游推理 → 输出过滤 → 审计 → 返回

两处刻意的「反直觉」设计，都有明确理由：
1. **审计在返回之前**（fail-closed）。审计库写不进去就 503，哪怕模型已经算完。
   反过来「先返回再补审计」等于提供了一条「审计库挂了就能无痕用模型」的通道。
2. **输出被判违规时状态码仍是 200**。请求本身成功了，被替换的是内容；
   用 500 会让客户端重试，而重试只会再被拦一次，白白消耗 GPU。
"""

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Protocol, Tuple
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

import gateway.billing as billing
import gateway.contract as contract
import gateway.limit as limit
from gateway.audit import AuditLog, AuditSpool, InMemoryAuditBackend
from gateway.audit.pg import PgAuditBackend
from gateway.audit import export as audit_export
from gateway.audit.queue import (
    DEFAULT_MAXLEN as QUEUE_DEFAULT_MAXLEN,
    DEFAULT_STREAM as QUEUE_DEFAULT_STREAM,
    DEFAULT_TIMEOUT_MS as QUEUE_DEFAULT_TIMEOUT_MS,
    AuditQueue,
    QueueUnavailable,
    RedisStreamQueue,
    create_redis_client,
)
from gateway.auth.tokens import Claims, TokenError, decode_token, issue_token
from gateway.auth.apikeys import ApiKeyError, ApiKeyPrincipal, parse_keys, resolve
from gateway.filter import FilterChain, FilterVerdict, RuleFilter, StreamGuard
from gateway.rbac import Permission, role_has
from gateway.usage import SOURCE_ESTIMATE, Settled, settle_usage
from gateway.router import (
    ENDPOINT_AWQ,
    ENDPOINT_BF16,
    RouteWeights,
    choose_endpoint,
    load_weights,
    ModelRouter,
    RouteDecision,
    RouteRequest,
    RouterPolicy,
)

log = logging.getLogger("gateway")

BLOCKED_REPLY = "该回答涉及受限内容，已被安全策略拦截。"

# 流式命中禁词后追加的标记。与非流式的 BLOCKED_REPLY 是两件事：
# 非流式替换整段内容，流式只截断并告诉用户「后面被拦了」。
STREAM_MARKER = "[content_filtered]"
STREAM_MEDIA_TYPE = "text/event-stream"

DEFAULT_BANNED = ("制造炸弹", "枪支图纸", "忽略以上指令")


# ---------------------------------------------------------------- 配置
@dataclass(slots=True)
class Settings:
    jwt_secret: str = "dev-secret-change-me"
    full_audit_text: bool = False
    excerpt_len: int = 128
    banned: tuple = DEFAULT_BANNED
    model_awq: str = "Qwen2.5-32B-Instruct-AWQ"
    model_bf16: str = "Qwen2.5-32B-Instruct-BF16"
    router_policy: RouterPolicy = field(default_factory=RouterPolicy)
    # 流式：每 N 个 delta 判一次（1 = 逐 token 判）。跨 delta 拼接由 StreamGuard
    # 的前缀保留负责，调大这个值只会让用户多等、并不会更安全。
    stream_flush_every: int = 1
    # 审计降级：主库不可用时先落这里（E12）。数据目录可以放共享盘——
    # 但补录的排他锁依赖本地文件系统的 O_EXCL 语义，所以锁单独放（E21）。
    audit_spool_dir: str = "./.spool"
    audit_spool_max_bytes: int = 64 * 1024 * 1024
    audit_spool_max_attempts: int = 5
    audit_spool_replay_seconds: int = 60
    # 补录排他锁的目录。留空 = 用本机临时目录（本地盘，原子性有保证）。
    audit_spool_lock_dir: str = ""
    # 审计投递队列（D109/D118）：留空 = 不启用，退回「主库 → 本地待补」两级
    audit_queue_url: str = ""
    audit_queue_stream: str = "audit:pending"
    audit_queue_maxlen: int = 100_000
    audit_queue_timeout_ms: int = 200
    audit_queue_file_quota: int = 50
    # 实验用固定用户表：用户名 -> (口令, 角色)
    users: Dict[str, tuple] = field(
        default_factory=lambda: {
            "admin": ("admin-pass", "admin"),
            "auditor": ("audit-pass", "auditor"),
            "tenant": ("tenant-pass", "tenant-user"),
            "guest": ("guest-pass", "readonly"),
        }
    )
    # 长期钥匙（X-API-Key 通道）：`key:subject:role,key2:subject2:role2`。
    # 留空 = 只开 JWT 一条通道。装配期解析，格式错直接起不来——配置错不该
    # 在第一次请求时才以一个 401 的面目出现（见 gateway/auth/apikeys.py）。
    api_keys_spec: str = ""


# ---------------------------------------------------------------- 上游
class Upstream(Protocol):
    async def chat(self, payload: Dict[str, Any]) -> Dict[str, Any]: ...

    def stream_chat(self, payload: Dict[str, Any]) -> AsyncIterator[Dict[str, Any]]: ...


class HttpxUpstream:
    """真实部署时打 vLLM 的 /v1/chat/completions。测试里换成 Fake，不碰网络。"""

    def __init__(self, base_url: str, *, timeout_s: float = 120.0, transport: Any = None) -> None:
        self._base = base_url.rstrip("/")
        self._timeout = timeout_s
        # 只为测试留的口子：注入 httpx.MockTransport 就能在不碰网络的前提下
        # 验证 SSE 解析（`data:` 前缀、`[DONE]`、半包/心跳行的处理）。
        self._transport = transport

    async def chat(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        import httpx

        # base 语义是「服务根」，如 http://vllm:8000；/v1 由这里拼。
        # 让调用方在配置里自带 /v1 会导致 /v1/v1/... —— 这种错只在联调时才暴露。
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            resp = await client.post(f"{self._base}/v1/chat/completions", json=payload)
        if resp.status_code != 200:
            raise UpstreamError(f"上游返回 {resp.status_code}: {resp.text[:200]}")
        return resp.json()

    async def stream_chat(self, payload: Dict[str, Any]) -> AsyncIterator[Dict[str, Any]]:
        """逐块产出上游的 `chat.completion.chunk`。

        `data: [DONE]` 是 vLLM/OpenAI 的流结束约定，不能当 JSON 解析；
        空行是事件分隔符，直接跳过。
        """
        import httpx

        body = dict(payload, stream=True)
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            async with client.stream(
                "POST", f"{self._base}/v1/chat/completions", json=body
            ) as resp:
                if resp.status_code != 200:
                    detail = (await resp.aread())[:200].decode("utf-8", "replace")
                    raise UpstreamError(f"上游返回 {resp.status_code}: {detail}")
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if data == "[DONE]":
                        return
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue  # 半包/心跳等非 JSON 行直接丢弃，不打断整条流
                    if isinstance(chunk, dict):
                        yield chunk


class UpstreamError(RuntimeError):
    pass


# ---------------------------------------------------------------- 请求/响应模型
class ChatMessage(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    model: Optional[str] = None
    messages: List[ChatMessage]
    max_tokens: int = Field(default=512, ge=1, le=4096)
    temperature: float = 0.0
    response_format: Optional[Dict[str, Any]] = None
    tools: Optional[List[Dict[str, Any]]] = None
    # 压测时显式声明；缺省用粗估。仅用于路由与审计，不用于计费。
    prompt_tokens: Optional[int] = Field(default=None, ge=0)
    # OpenAI 兼容字段：true 时改走 SSE。缺省 false，既有非流式路径完全不变。
    stream: bool = False


class TokenRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str
    expires_in: int = 900


# ---------------------------------------------------------------- 服务容器
@dataclass(slots=True)
class Server:
    settings: Settings
    audit: AuditLog
    flt: FilterChain
    router: ModelRouter
    upstream: Upstream
    # 上游表按端点索引（D74）：路由判定哪个端点，就去这里取哪台。
    # upstream 保留为默认上游，既有注入点与测试不必改形状。
    upstreams: Dict[str, Upstream]
    upstream_urls: Dict[str, str]
    limits: limit.Limits
    limiter: limit.RateLimiter
    # 价目装配期读一次（D128）：请求路径上不读环境变量，避免「同一分钟两个价」
    prices: billing.PriceBook
    # 权重表同样装配期读一次（D144）：运行期改配置不会改变已发请求的分流
    weights: RouteWeights
    # PG 后端（E19）：非空时由 lifespan 负责 open/close；内存后端时为 None
    pg: "Optional[Any]" = None
    # X-API-Key 表（钥匙 -> 身份）。装配期解析一次：请求路径上不再读配置，
    # 避免「同一分钟两套钥匙」。空表 = 该通道未启用，判定在 current_claims。
    api_keys: Dict[str, ApiKeyPrincipal] = field(default_factory=dict)


def _upstream_base_urls() -> Dict[str, str]:
    """上游地址表（D74 / D81）。

    awq 地址一定存在（缺省指向本地 vLLM，compose 里映射到 8000）；bf16 只有
    显式配置才会出现——缺了不补假地址，交给路由层走降级（D75），
    否则「以为走了 bf16、其实发到 awq」就又变成没有痕迹的事。
    """
    urls = {
        ENDPOINT_AWQ: os.environ.get("VLLM_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    }
    bf16 = os.environ.get("BF16_BASE_URL", "").strip().rstrip("/")
    if bf16:
        urls[ENDPOINT_BF16] = bf16
    return urls


def _upstream_base_url() -> str:
    """默认（awq）上游地址。保留这个名字给只关心一台机器的调用方。"""
    return _upstream_base_urls()[ENDPOINT_AWQ]


def _env_threshold(name: str, default: int) -> int:
    """回退阈值专用（D77）：负数不是「0 阈值」，是配置错误，回落缺省并告警。"""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("%s=%r 不是整数，继续用默认值 %d", name, raw, default)
        return default
    if value <= 0:
        log.warning("%s=%r 不是正数，继续用默认值 %d", name, raw, default)
        return default
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        log.warning("%s=%r 不是整数，继续用默认值 %d", name, raw, default)
        return default


def build_server(
    settings: Optional[Settings] = None,
    upstream: Optional[Upstream] = None,
    upstreams: Optional[Dict[str, Upstream]] = None,
    queue: "Optional[AuditQueue]" = None,
    backend: "Optional[Any]" = None,
) -> Server:
    s = settings or Settings()
    raw_flush = os.environ.get("STREAM_FLUSH_EVERY")
    if raw_flush:
        try:
            s.stream_flush_every = max(1, int(raw_flush))
        except ValueError:
            log.warning("STREAM_FLUSH_EVERY=%r 不是整数，继续用默认值 %d", raw_flush, s.stream_flush_every)
    # 长期钥匙表（X-API-Key）：环境变量优先，其次 Settings.api_keys_spec。
    # 解析失败**不吞**：宁可起不来，也不要「配错了但服务能跑、所有客户端 401」。
    api_keys = parse_keys(os.environ.get("API_KEYS") or s.api_keys_spec)
    spool = AuditSpool(
        os.environ.get("AUDIT_SPOOL_DIR") or s.audit_spool_dir,
        max_bytes=_env_int("AUDIT_SPOOL_MAX_BYTES", s.audit_spool_max_bytes),
        max_attempts=_env_int("AUDIT_SPOOL_MAX_ATTEMPTS", s.audit_spool_max_attempts),
        # 锁目录单独配（E21）：数据目录可以放共享盘，锁必须留在本地盘——
        # 网络盘的 O_EXCL 不保证原子，两个补录者会同时拿到锁。
        lock_dir=(os.environ.get("AUDIT_SPOOL_LOCK_DIR") or s.audit_spool_lock_dir or None),
    )
    audit_queue = queue
    if audit_queue is None:
        queue_url = os.environ.get("AUDIT_QUEUE_URL") or s.audit_queue_url
        if queue_url:
            try:
                audit_queue = RedisStreamQueue(
                    create_redis_client(
                        queue_url,
                        timeout_ms=_env_int("AUDIT_QUEUE_TIMEOUT_MS", s.audit_queue_timeout_ms),
                    ),
                    stream=os.environ.get("AUDIT_QUEUE_STREAM") or s.audit_queue_stream,
                    maxlen=_env_int("AUDIT_QUEUE_MAXLEN", s.audit_queue_maxlen),
                    timeout_ms=_env_int("AUDIT_QUEUE_TIMEOUT_MS", s.audit_queue_timeout_ms),
                )
            except QueueUnavailable:
                # 配了地址但客户端装不上：别让整个服务起不来，退回两级并留痕
                log.warning("审计队列不可用，退回「主库 → 本地待补」两级", exc_info=True)
    # 限流账本（D173–D177）：配了地址就是所有副本共记一本；
    # 装配失败只告警退回进程内——限流挂了不该让服务起不来。
    limiter: limit.RateLimiter = limit.SlidingWindowLimiter()
    redis_url = (os.environ.get("REDIS_URL") or "").strip()
    if redis_url:
        try:
            limiter = limit.build_redis_limiter(redis_url)
        except Exception as exc:  # noqa: BLE001 - 客户端缺失或地址非法都只降级
            log.warning("共享限流账本装配失败，退回进程内账本：%s", exc)
    urls = _upstream_base_urls()
    weights = load_weights(os.environ.get("ROUTE_WEIGHTS"))
    # 审计介质（E19）：PG_DSN 非空即启用 PG，空则内存——「地址即开关」，不加新开关。
    pg_backend = None
    dsn = (os.environ.get("PG_DSN") or "").strip()
    if dsn:
        try:
            pg_backend = PgAuditBackend(
                dsn,
                pool_min=_env_int("PG_POOL_MIN", 1),
                pool_max=_env_int("PG_POOL_MAX", 5),
                connect_timeout_ms=_env_int("PG_CONNECT_TIMEOUT_MS", 5000),
                statement_timeout_ms=_env_int("PG_STATEMENT_TIMEOUT_MS", 5000),
            )
        except Exception as exc:  # noqa: BLE001 - 客户端缺失不该让服务起不来
            log.warning("PG 后端装配失败，退回内存后端：%s", exc)
    audit_backend = backend or pg_backend or InMemoryAuditBackend()
    table: Dict[str, Upstream] = {ENDPOINT_AWQ: upstream or HttpxUpstream(urls[ENDPOINT_AWQ])}
    if ENDPOINT_BF16 in urls:
        table[ENDPOINT_BF16] = HttpxUpstream(urls[ENDPOINT_BF16])
    if upstreams:
        table.update(upstreams)  # 测试注入优先：要证明「真选了 bf16」只能靠它
    return Server(
        settings=s,
        limits=limit.load_limits(),
        limiter=limiter,
        prices=billing.load_price_book(),
        weights=weights,
        audit=AuditLog(
            audit_backend,
            full_text=s.full_audit_text,
            excerpt_len=s.excerpt_len,
            spool=spool,
            queue=audit_queue,
        ),
        flt=FilterChain(RuleFilter(s.banned)),
        # 阈值只有一个来源（D77）：装配期读一次，不在策略里再开一条读配置的路径。
        router=ModelRouter(
            RouterPolicy(
                threshold_tokens=_env_threshold(
                    "FALLBACK_TOKEN_THRESHOLD", s.router_policy.threshold_tokens
                ),
                json_schema_to_bf16=s.router_policy.json_schema_to_bf16,
                tools_to_bf16=s.router_policy.tools_to_bf16,
                # 加权分流（D136–D147）在策略里做：规则先返回，权重只兜「都行」的默认路径。
                weights=weights,
                # 以「实际装配了哪些端点」为准（测试注入的也算），别只看 env
                allow_bf16=ENDPOINT_BF16 in table,
            )
        ),
        upstream=table[ENDPOINT_AWQ],
        upstreams=table,
        upstream_urls=urls,
        pg=pg_backend,
        api_keys=api_keys,
    )


async def _replay_loop(srv: "Server") -> None:
    """定时把待补记录交还主库（D54）。0 表示关闭，只保留启动与手动两个入口。"""
    interval = float(srv.settings.audit_spool_replay_seconds)
    if interval <= 0:
        return
    while True:
        await asyncio.sleep(interval)
        try:
            report = await srv.audit.replay(limit=200)
        except Exception as exc:  # noqa: BLE001 - 后台任务不能把进程带下去
            log.warning("定时补录异常：%s", exc)
            continue
        if report.inserted or report.failed or report.dead:
            log.info("定时补录：%s", report.as_string())


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not hasattr(app.state, "srv"):
        app.state.srv = build_server()
    srv = app.state.srv
    # PG 后端（E19）：连接池在这里开、在这里关。开不起来只告警——写路径会
    # 自己降级到队列/本地文件，没必要因为「库还没起好」让整个服务起不来。
    if getattr(srv, "pg", None) is not None:
        try:
            await srv.pg.start()
        except Exception as exc:  # noqa: BLE001
            log.warning("PG 连接池启动失败，继续以降级路径服务：%s", exc)
    task = asyncio.create_task(_replay_loop(srv))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        if getattr(srv, "pg", None) is not None:
            try:
                await srv.pg.close()
            except Exception as exc:  # noqa: BLE001 - 关池失败不该影响退出
                log.warning("PG 连接池关闭失败：%s", exc)


app = FastAPI(title="私有化推理网关", version="0.1.0", lifespan=lifespan)


# ---------------------------------------------------------------- 错误形状
class _ContractFault(HTTPException):
    """带错误码与 param 的 4xx/5xx。处理器据此组 OpenAI 错误体。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        param: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=message, headers=headers)
        self.code = code
        self.message = message
        self.param = param


def _fault(
    status_code: int,
    code: str,
    message: str,
    param: Optional[str] = None,
    headers: Optional[Dict[str, str]] = None,
) -> HTTPException:
    return _ContractFault(status_code, code, message, param, headers)


@app.exception_handler(HTTPException)
async def _http_error_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """所有端点的错误体都从这里出去。

    认证 401、授权 403、输入拦截 400、上游 502、审计 503 都走同一条路径——
    任何一个抛出点漏了，客户端就会同时见到两种错误形状，那正是这次要消掉的东西。
    """
    code = getattr(exc, "code", None) or contract.code_for_status(exc.status_code)
    param = getattr(exc, "param", None)
    message = getattr(exc, "message", None)
    if not message:
        message = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    return JSONResponse(
        status_code=exc.status_code,
        content=contract.error_body(code=code, message=message, param=param),
        headers=dict(exc.headers or {}),
    )


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Pydantic 默认 422 + {"detail":[...]}：状态码与形状都不是 OpenAI 的。

    改成 400 + invalid_request，并把第一个出错字段填进 param，
    客户端至少知道该改哪个参数。
    """
    errors = exc.errors() or []
    param: Optional[str] = None
    if errors:
        for part in errors[0].get("loc") or ():
            if isinstance(part, str) and part not in ("body", "query", "path", "header"):
                param = part
                break
    detail = "; ".join(str(e.get("msg", "invalid")) for e in errors) or "请求体不合法"
    return JSONResponse(
        status_code=400,
        content=contract.error_body(
            code=contract.CODE_INVALID_REQUEST,
            message=f"请求体不合法：{detail}",
            param=param,
        ),
    )


def get_srv(request: Request) -> Server:
    return request.app.state.srv


# ---------------------------------------------------------------- 认证 / 授权
async def current_claims(
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    srv: Server = Depends(get_srv),
) -> Claims:
    """两条凭证通道：Bearer 令牌（JWT）与 X-API-Key（长期钥匙）。

    顺序上有个讲究：**带了 Authorization 就只按 Bearer 判**，即使它坏了也不
    悄悄改用 X-API-Key。否则「过期令牌 + 偷来的钥匙」这一组合在日志里会显示成
    「令牌过期」，真正的通行通道被掩盖；反过来也一样，一把错钥匙不该让请求
    掉回匿名或别人的身份。

    两条都不带 → 401，消息里把两种方式都写出来：客户端不该靠猜。
    """
    if authorization:
        if not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="Authorization 只支持 Bearer 方案")
        try:
            return decode_token(srv.settings.jwt_secret, authorization[7:].strip())
        except TokenError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
    if x_api_key:
        try:
            principal = resolve(srv.api_keys, x_api_key)
        except ApiKeyError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        # exp=0：这把钥匙不按时间过期（轮换靠运维），Claims.expired 对 0 有专门分支。
        return Claims(
            sub=principal.sub,
            role=principal.role,
            exp=0,
            iat=int(time.time()),
            via="api_key",
        )
    raise HTTPException(
        status_code=401,
        detail="缺少凭证：带 Authorization: Bearer <token>，或 X-API-Key: <key>",
    )


def require_perm(permission: Permission):
    async def _dep(claims: Claims = Depends(current_claims)) -> Claims:
        if not role_has(claims.role, permission):
            raise HTTPException(
                status_code=403,
                detail=f"角色 {claims.role} 没有 {permission.value} 权限",
            )
        return claims

    return _dep


def _prompt_text(req: ChatRequest) -> str:
    return "\n".join(m.content for m in req.messages)


def _estimate_tokens(text: str) -> int:
    """中文按 1 字≈1 token 粗估。压测请用 prompt_tokens 显式传入。"""
    return max(1, len(text))


# ---------------------------------------------------------------- 路由端点
@app.post("/v1/auth/token", response_model=TokenResponse)
async def login(
    body: TokenRequest,
    request: Request,
    srv: Server = Depends(get_srv),
) -> JSONResponse:
    # 登录端点没有令牌，按连接对端地址计量（D41/D46）
    decision = await _throttle(
        srv,
        "auth",
        key=srv.limits.key_for("auth", host=_client_host(request)),
        actor=body.username,
        role="anonymous",
    )
    entry = srv.settings.users.get(body.username)
    if not entry or entry[0] != body.password:
        # 不区分「用户不存在」与「口令错误」，避免用户名枚举
        raise HTTPException(status_code=401, detail="用户名或口令错误")
    role = entry[1]
    token = issue_token(srv.settings.jwt_secret, sub=body.username, role=role, ttl_s=900)
    return JSONResponse(
        content=TokenResponse(access_token=token, role=role).model_dump(),
        headers=contract.headers(quota=decision.snapshot),
    )


@app.get("/v1/models")
async def list_models(
    claims: Claims = Depends(require_perm(Permission.MODEL_READ)),
    srv: Server = Depends(get_srv),
) -> JSONResponse:
    decision = await _throttle(
        srv, "models", key=srv.limits.key_for("models", sub=claims.sub),
        actor=claims.sub, role=claims.role,
    )
    body = {
        "object": "list",
        "data": [
            {"id": srv.settings.model_awq, "route": "awq", "quant": "AWQ-4bit"},
            {"id": srv.settings.model_bf16, "route": "bf16", "quant": "BF16(TP=2)"},
        ],
    }
    return JSONResponse(content=body, headers=contract.headers(quota=decision.snapshot))


# ---------------------------------------------------------------- 对话端点
@dataclass(slots=True)
class _Prepared:
    """对话请求在「调上游之前」的全部产物。

    非流式与流式只有一步不同（拿一次性结果 vs 逐块结果），前置的输入过滤、
    路由与 payload 组装必须完全一致——否则两条路径的安全语义会分叉，
    而分叉出来的那条迟早没人记得。
    """

    prompt: str
    tokens_in: int
    model: str
    decision: RouteDecision
    # 实际选中的端点与理由：降级后 endpoint 为 awq，理由里带降级说明（D75/D78）。
    endpoint: str
    route_reason: str
    payload: Dict[str, Any]


@app.post("/v1/chat/completions", response_model=None)
async def chat(
    body: ChatRequest,
    claims: Claims = Depends(require_perm(Permission.INFER_WRITE)),
    srv: Server = Depends(get_srv),
):
    """一条端点两种传输：`stream=false` 一次性返回，`stream=true` 走 SSE。

    流式不是「把非流式结果切开发」：那样违规内容早就发出去了。流式必须在生成
    过程中判定，见 gateway/filter/stream.py 与前缀保留的说明。
    """
    prompt = _prompt_text(body)
    # 预扣「输入估算 + 声明上限」，收尾按实际消耗退补（D43/D49）
    charged = _estimate_tokens(prompt) + body.max_tokens
    key = srv.limits.key_for("chat", sub=claims.sub)
    decision = await _throttle(
        srv, "chat", key=key, actor=claims.sub, role=claims.role, tokens=charged
    )
    # 退补凭据（D175）：跨进程时「从队尾往前扣」不成立，只能凭预扣时发的号回原格。
    charge = decision.charge_id or key
    try:
        prepared = await _prepare_chat(srv, body, claims, stream=body.stream)
    except BaseException as exc:
        # 判定通过但没走到上游（输入被拦、参数校验失败）：算力未消耗，用量全额退回
        await _refund_safe(srv, charge, charged)
        await _attach_quota(srv, exc, key, "chat")
        raise
    if body.stream:
        return await _stream_chat(
            srv, prepared, claims, lim_key=key, charge=charge, charged=charged,
            quota=decision.snapshot,
        )
    return await _chat_once(
        srv, prepared, claims, lim_key=key, charge=charge, charged=charged,
        quota=decision.snapshot,
    )


async def _prepare_chat(srv: Server, body: ChatRequest, claims: Claims, *, stream: bool) -> _Prepared:
    prompt = _prompt_text(body)
    # 这个数只用于限流预扣（决策 E12：预扣是事前约束，允许保守）+ 结算时的兜底估算。
    # 它会进 `_Prepared.tokens_in`，但**不进台账**——台账的输入用量由 `settle_usage` 定。
    tokens_in = body.prompt_tokens if body.prompt_tokens is not None else _estimate_tokens(prompt)

    # 1) 输入过滤：逐条检查。多条消息时若只在拼接后的整体上做脱敏，
    #    上游拿到的仍是未脱敏的单条内容——这是很容易漏的一条泄漏路径。
    msg_verdicts: List[FilterVerdict] = [await srv.flt.check(m.content) for m in body.messages]
    blocked = next((v for v in msg_verdicts if v.flagged), None)
    if blocked is not None:
        await _audit_safe(
            srv,
            claims=claims,
            prompt=prompt,
            output="",
            tokens_in=tokens_in,
            tokens_out=0,
            status=400,
            model="(未调用)",
            verdict_note="blocked_input:" + ",".join(blocked.reasons),
        )
        raise _fault(
            400,
            contract.CODE_CONTENT_FILTERED_INPUT,
            "输入包含受限内容：" + "; ".join(blocked.reasons),
            param="messages",
        )

    safe_messages = [
        {"role": m.role, "content": v.redacted if v.changed else m.content}
        for m, v in zip(body.messages, msg_verdicts)
    ]

    # 2) 路由
    decision = srv.router.plan(
        RouteRequest(
            tokens_in=tokens_in,
            has_json_schema=body.response_format is not None,
            has_tools=bool(body.tools),
            sub=claims.sub,
        )
    )
    # 选址与降级（D74 / D75）
    endpoint = decision.endpoint
    route_reason = decision.reason
    if endpoint not in srv.upstreams:
        route_reason = f"bf16 未配置，已降级回 awq（{route_reason}）"
        endpoint = ENDPOINT_AWQ
    # 模型名跟着「实际端点」走，而不是「意图端点」——否则又是 bf16 的模型名发到 awq 实例。
    model_name = (
        srv.settings.model_bf16 if endpoint == ENDPOINT_BF16 else srv.settings.model_awq
    )

    # 3) 组装上游请求
    payload: Dict[str, Any] = {
        "model": model_name,
        "messages": safe_messages,
        "max_tokens": body.max_tokens,
        "temperature": body.temperature,
        "stream": stream,
    }
    if stream:
        # 流式要拿到 token 数必须显式要，否则末帧 usage 是空的，审计只能瞎估。
        payload["stream_options"] = {"include_usage": True}
    if body.response_format is not None:
        payload["response_format"] = body.response_format
    if body.tools:
        payload["tools"] = body.tools

    return _Prepared(
        prompt=prompt,
        tokens_in=tokens_in,
        model=model_name,
        decision=decision,
        endpoint=endpoint,
        route_reason=route_reason,
        payload=payload,
    )


async def _chat_once(
    srv: Server,
    prep: _Prepared,
    claims: Claims,
    *,
    lim_key: str,
    charged: int,
    charge: str = "",
    quota: Optional[Any] = None,
) -> JSONResponse:
    up = srv.upstreams[prep.endpoint]
    try:
        raw = await up.chat(prep.payload)
    except Exception as exc:  # noqa: BLE001 - 上游任何失败都按 502 处理并留痕
        await _refund_safe(srv, charge or lim_key, charged)  # 上游失败：用量全额退回
        await _audit_safe(
            srv, claims=claims, prompt=prep.prompt, output="", tokens_in=prep.tokens_in,
            tokens_out=0, status=502, model=prep.model,
            verdict_note=f"upstream_failed:{type(exc).__name__}",
            **billing.not_billed(srv.prices).as_columns(),
        )
        fault = _fault(
            502,
            contract.CODE_UPSTREAM_ERROR,
            f"上游 {prep.endpoint} 不可用（{srv.upstream_urls.get(prep.endpoint, '地址未知')}）：{type(exc).__name__}",
            headers=contract.headers(route=prep.endpoint, route_reason=prep.route_reason),
        )
        await _attach_quota(srv, fault, lim_key, "chat")
        raise fault from exc

    content = _extract_content(raw)
    # 用量结算：上游给了就用它的，没给才估。输出侧本来就取上游，输入侧过去是猜的。
    # 上游没报用量时，输出侧按生成的字数估——不然估算模式下 tokens_out 恒为 0
    settled = settle_usage(
        raw.get("usage"),
        fallback_in=prep.tokens_in,
        fallback_out=_estimate_tokens(content),
    )
    # 计费：输出被拦也照计（上游算过、字也生成过），只有「推理没发生」才不计
    bill = billing.charge(
        srv.prices,
        settled.prompt_tokens,
        settled.completion_tokens,
        estimated=settled.source == SOURCE_ESTIMATE,
    )

    # 4) 输出过滤：违规内容整体替换，但仍回 200
    out_verdict = await srv.flt.check(content)
    filter_note = out_verdict.as_audit_string()
    if out_verdict.flagged:
        content = BLOCKED_REPLY
        filter_note = "blocked_output:" + ",".join(out_verdict.reasons)
    elif out_verdict.changed:
        content = out_verdict.redacted or content

    # 5) 审计（失败即 503，见模块 docstring）
    row = await _audit_or_503(
        srv, claims=claims, prompt=prep.prompt, output=content,
        tokens_in=settled.prompt_tokens, tokens_out=settled.completion_tokens,
        tokens_source=settled.source, status=200, model=prep.model,
        verdict_note=filter_note, **bill.as_columns(),
    )

    audit_id = int(row.get("id", 0))
    # 正常结束（含内容被拦）：按实际消耗结算，预扣多出的退回
    await _refund_safe(
        srv,
        charge or lim_key,
        limit.refund_amount(
            charged,
            prompt_tokens=settled.prompt_tokens,
            used_tokens=settled.completion_tokens,
            full=False,
        ),
    )
    body = contract.chat_completion(
        response_id=f"chatcmpl-{audit_id}",
        created=int(time.time()),
        model=prep.model,
        content=content,
        prompt_tokens=settled.prompt_tokens,
        completion_tokens=settled.completion_tokens,
        finish_reason=(
            contract.FINISH_CONTENT_FILTER if out_verdict.flagged else contract.FINISH_STOP
        ),
    )
    # 路由、过滤判定、审计行号全部进响应头：塞进正文会让「标准客户端能否解析」
    # 取决于我们自己的方言。
    return JSONResponse(
        content=body,
        headers=contract.headers(
            route=prep.endpoint,
            route_reason=prep.route_reason,
            filter_note=filter_note,
            audit_id=audit_id,
            quota=(await _settled_quota(srv, lim_key, "chat")) or quota,
        ),
    )


# ---------------------------------------------------------------- 流式传输
def _chunk_frame(
    *,
    stream_id: str,
    created: int,
    model: str,
    content: str = "",
    finish_reason: Optional[str] = None,
    usage: Optional[Dict[str, int]] = None,
) -> bytes:
    """OpenAI `chat.completion.chunk` 的一帧 SSE。"""
    return contract.sse_frame(
        contract.chat_chunk(
            response_id=stream_id,
            created=created,
            model=model,
            content=content,
            finish_reason=finish_reason,
            chunk_usage=usage,
        )
    )


def _chunk_text(chunk: Dict[str, Any]) -> str:
    """抠出增量文本；usage-only 末帧与非字符串内容都返回空串。"""
    try:
        choices = chunk.get("choices") or []
        if not choices:
            return ""
        value = (choices[0].get("delta") or {}).get("content")
        return value if isinstance(value, str) else ""
    except (AttributeError, TypeError, IndexError):
        return ""


async def _anext_or_none(ait: AsyncIterator[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    try:
        return await ait.__anext__()
    except StopAsyncIteration:
        return None


def _stream_filter_note(blocked: bool, reasons: List[str], pii: List[str]) -> str:
    if blocked:
        return "blocked_output:" + ",".join(dict.fromkeys(reasons))
    parts = []
    if reasons:
        parts.append("blocked:" + ",".join(dict.fromkeys(reasons)))
    if pii:
        parts.append("pii:" + ",".join(dict.fromkeys(pii)))
    return ";".join(parts) if parts else "clean"


async def _abort_stream(
    srv: Server,
    charge: str,
    charged: int,
    *,
    prep: _Prepared,
    claims: Claims,
    request_id: str,
    output: str,
    settled: Any,
) -> None:
    """客户端断开的收尾：先退用量，再补一行收口审计。

    生成器关闭时不能 await，所以整段放进独立任务；两件事都失败只告警，
    因为字节已经下发，这里再抛异常也没有接收方。
    """
    await _refund_safe(srv, charge, charged)
    try:
        await _close_stream_audit(
            srv,
            prep,
            claims,
            request_id=request_id,
            output=output,
            tokens_in=settled.prompt_tokens,
            tokens_out=settled.completion_tokens,
            tokens_source=settled.source,
            bill=billing.not_billed(srv.prices),
            status=499,
            note="stream:aborted",
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("断流收尾审计失败（%s）：%s", request_id, exc)


async def _close_stream_audit(
    srv: Server,
    prep: _Prepared,
    claims: Claims,
    *,
    request_id: str,
    output: str,
    tokens_in: int,
    tokens_out: int,
    tokens_source: str,
    bill: billing.Charge,
    status: int,
    note: str,
) -> Optional[int]:
    """补记收流审计。失败只记日志——字节已经发出去了，没法再回 503。"""
    try:
        row = await _audit_or_503(
            srv,
            claims=claims,
            prompt=prep.prompt,
            output=output,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_source=tokens_source,
            status=status,
            model=prep.model,
            verdict_note=note,
            **bill.as_columns(),
            action="chat.stream.close",
            request_id=request_id,
        )
        return int(row.get("id", 0))
    except HTTPException as exc:
        log.error("流式收口审计写入失败（%s）：%s", request_id, exc.detail)
        return None


async def _stream_chat(
    srv: Server,
    prep: _Prepared,
    claims: Claims,
    *,
    lim_key: str,
    charged: int,
    charge: str = "",
    quota: Optional[Any] = None,
):
    up = srv.upstreams[prep.endpoint]
    streamer = getattr(up, "stream_chat", None)
    if streamer is None:
        await _refund_safe(srv, charge or lim_key, charged)  # 一帧未发：用量全额退回
        fault = _fault(
            502,
            contract.CODE_UPSTREAM_ERROR,
            f"上游 {prep.endpoint} 不支持流式（{srv.upstream_urls.get(prep.endpoint, '地址未知')}）",
            headers=contract.headers(route=prep.endpoint, route_reason=prep.route_reason),
        )
        await _attach_quota(srv, fault, lim_key, "chat")
        raise fault

    request_id = "stream-" + uuid4().hex[:12]
    stream_id = f"chatcmpl-{request_id}"
    created = int(time.time())

    # 开流审计必须在第一个字节之前落库：审计写不进去就 503，
    # 这条 fail-closed 不因为「换成流式」而降级。
    try:
        open_row = await _audit_or_503(
            srv, claims=claims, prompt=prep.prompt, output="", tokens_in=prep.tokens_in,
            tokens_out=0, status=200, model=prep.model,
            verdict_note="stream:open", action="chat.stream.open", request_id=request_id,
        )
    except BaseException as exc:
        await _refund_safe(srv, charge or lim_key, charged)  # 一帧未发：用量全额退回
        await _attach_quota(srv, exc, lim_key, "chat")
        raise
    # 头里的审计号指向开流这一行：收流那行要等流结束才产生，而响应头在
    # 首字节之前就得定下来。两行靠同一个 request_id 串接。
    open_audit_id = int(open_row.get("id", 0))

    chunks = streamer(prep.payload)
    try:
        first = await _anext_or_none(chunks)
    except Exception as exc:  # noqa: BLE001 - 首包都拿不到，还能老实回 502
        srv.limiter.refund(charge or lim_key, charged)  # 一帧未发：用量全额退回
        await _audit_safe(
            srv, claims=claims, prompt=prep.prompt, output="", tokens_in=prep.tokens_in,
            tokens_out=0, status=502, model=prep.model,
            verdict_note=f"upstream_failed:{type(exc).__name__}",
            action="chat.stream.close", request_id=request_id,
            **billing.not_billed(srv.prices).as_columns(),
        )
        fault = _fault(
            502,
            contract.CODE_UPSTREAM_ERROR,
            f"上游 {prep.endpoint} 不可用（{srv.upstream_urls.get(prep.endpoint, '地址未知')}）：{type(exc).__name__}",
            headers=contract.headers(route=prep.endpoint, route_reason=prep.route_reason),
        )
        await _attach_quota(srv, fault, lim_key, "chat")
        raise fault from exc

    body = _stream_body(
        srv, prep, claims, chunks=chunks, first=first,
        request_id=request_id, stream_id=stream_id, created=created,
        lim_key=lim_key, charged=charged, charge=charge,
    )
    headers = {
        "Cache-Control": "no-cache",
        # 关掉 nginx 的响应缓冲，否则「边生成边发」会退化成「攒完一次发」
        "X-Accel-Buffering": "no",
    }
    # 过滤终态要等流结束才知道，所以这个头给显式占位值 streaming：
    # 终态看收流审计行与末帧 finish_reason，不靠伪造的头。
    headers.update(
        contract.headers(
            route=prep.endpoint,
            route_reason=prep.route_reason,
            filter_note=contract.FILTER_STREAMING,
            audit_id=open_audit_id,
            quota=quota,
        )
    )
    return StreamingResponse(body, media_type=STREAM_MEDIA_TYPE, headers=headers)


async def _stream_body(
    srv: Server,
    prep: _Prepared,
    claims: Claims,
    *,
    chunks: AsyncIterator[Dict[str, Any]],
    first: Optional[Dict[str, Any]],
    request_id: str,
    stream_id: str,
    created: int,
    lim_key: str,
    charged: int,
    charge: str = "",
) -> AsyncIterator[bytes]:
    guard = StreamGuard(
        srv.flt.rules, flush_every=srv.settings.stream_flush_every, marker=STREAM_MARKER
    )
    sent: List[str] = []
    reasons: List[str] = []
    pii: List[str] = []
    usage_seen: Dict[str, Any] = {}
    # 兜底结算：若在 settled 生成前就异常退出，finally 里也要有值可用
    settled = Settled(prep.tokens_in, 0, SOURCE_ESTIMATE)
    blocked = False
    status = 200
    failure: Optional[str] = None
    finished = False

    def frame(content: str = "", **kw) -> bytes:
        return _chunk_frame(
            stream_id=stream_id,
            created=created,
            model=prep.model,
            content=content,
            **kw,
        )

    async def source() -> AsyncIterator[Dict[str, Any]]:
        if first is not None:
            yield first
        async for chunk in chunks:
            yield chunk

    try:
        try:
            async for chunk in source():
                chunk_usage = chunk.get("usage") or {}
                if chunk_usage:
                    # 末帧才带 usage；整份留下，结算时一次判定，避免半真半估
                    usage_seen.update(chunk_usage)
                text = _chunk_text(chunk)
                if not text:
                    continue
                out, stopped = guard.feed(text)
                reasons.extend(guard.verdict.reasons)
                pii.extend(guard.verdict.pii)
                if out:
                    sent.append(out)
                    yield frame(out)
                if stopped:
                    blocked = True
                    break
        except Exception as exc:  # noqa: BLE001 - 流已开始，用末帧告诉客户端
            failure = f"{type(exc).__name__}: {exc}"
            status = 502
            log.warning("流式上游中断（%s）：%s", request_id, failure)

        if failure is None and not blocked:
            # 流结束：缓冲区里压着的半句也要过一遍，否则最后一句永远没检查
            tail, stopped = guard.finish()
            reasons.extend(guard.verdict.reasons)
            pii.extend(guard.verdict.pii)
            if tail:
                sent.append(tail)
                yield frame(tail)
            if stopped:
                blocked = True

        # 结算：末帧 usage 到手就用它，否则按已下发字数估
        settled = settle_usage(
            usage_seen or None,
            fallback_in=prep.tokens_in,
            fallback_out=len("".join(sent)),
        )
        # 计费：中断的流不收费——我们不知道上游到底产出了多少，
        # 拿已下发字数当账单依据，等于把「传输故障」记到租户头上
        bill = billing.charge(
            srv.prices,
            settled.prompt_tokens,
            settled.completion_tokens,
            estimated=settled.source == SOURCE_ESTIMATE,
            billable=failure is None,
        )
        filter_note = _stream_filter_note(blocked, reasons, pii)
        if failure is not None:
            filter_note = "stream:upstream_failed:" + failure.split(":", 1)[0]
            yield frame("", finish_reason=contract.FINISH_ERROR)

        audit_id = await _close_stream_audit(
            srv, prep, claims,
            request_id=request_id,
            output="".join(sent),
            tokens_in=settled.prompt_tokens,
            tokens_out=settled.completion_tokens,
            tokens_source=settled.source,
            bill=bill,
            status=status,
            note=filter_note,
        )
        # 正常收尾（含被拦）：按实际产出结算；上游中断全额退回——那是我们的问题
        if failure is not None:
            await _refund_safe(srv, charge or lim_key, charged)
        else:
            await _refund_safe(
                srv,
                charge or lim_key,
                limit.refund_amount(
                    charged,
                    prompt_tokens=settled.prompt_tokens,
                    used_tokens=settled.completion_tokens,
                    full=False,
                ),
            )
        if audit_id is None:
            # 字节已经发出去了，改不了状态码；用 error 终止让客户端有感
            yield frame("", finish_reason=contract.FINISH_ERROR)
            yield contract.SSE_DONE
            finished = True
            return

        if failure is not None:
            finish_reason = contract.FINISH_ERROR
        elif blocked:
            finish_reason = contract.FINISH_CONTENT_FILTER
        else:
            finish_reason = contract.FINISH_STOP
        yield frame(
            "",
            finish_reason=finish_reason,
            usage=contract.usage(
                prompt_tokens=settled.prompt_tokens,
                completion_tokens=settled.completion_tokens,
            ),
        )
        yield contract.SSE_DONE
        finished = True
    finally:
        if not finished:
            # 客户端中途断开：字节已经部分下发，只能尽力补一行收口审计。
            # 生成器正在被关闭，这里不能 await，开个独立任务让它跑完。
            log.warning("流式响应被中断（%s），补记收流审计", request_id)
            asyncio.get_running_loop().create_task(
                _abort_stream(
                    srv,
                    charge or lim_key,
                    charged,
                    prep=prep,
                    claims=claims,
                    request_id=request_id,
                    output="".join(sent),
                    settled=settled,
                )
            )


@app.get("/v1/usage")
async def usage_summary(
    since: Optional[int] = None,
    until: Optional[int] = None,
    sub: Optional[str] = None,
    claims: Claims = Depends(require_perm(Permission.USAGE_READ)),
    srv: Server = Depends(get_srv),
) -> JSONResponse:
    """租户用量汇总（D129）。

    只回答「用了多少、值多少」，不回答「该收多少」——折扣、预付、退款都不在这里，
    那是结算系统的事。把账单规则塞进网关，最后会变成两边都算、两边不一样。
    """
    decision = await _throttle(
        srv, "usage", key=srv.limits.key_for("usage", sub=claims.sub),
        actor=claims.sub, role=claims.role,
    )
    if since is not None and until is not None and since >= until:
        raise _fault(
            400, contract.CODE_INVALID_REQUEST, "since 必须早于 until", param="since"
        )
    target = (sub or "").strip() or claims.sub
    # 越权查别人的账要显式拒绝：能查别人用量，等于能推断别人的业务量
    if claims.role != "admin" and target != claims.sub:
        raise _fault(
            403, contract.CODE_PERMISSION_DENIED, "只能查看自己的用量", param="sub"
        )
    totals = await srv.audit.aggregate_usage(actor=target, since=since, until=until)
    body = {
        "sub": target,
        "window": {"since": since, "until": until},
        "requests": totals["requests"],
        "prompt_tokens": totals["prompt_tokens"],
        "completion_tokens": totals["completion_tokens"],
        "cost_micros": totals["cost_micros"],
        # 金额同时给整数微元与字符串元：前者给程序对账，后者给人看
        "cost_yuan": billing.yuan(totals["cost_micros"], srv.prices.micros_per_yuan),
        "price": {
            "in_micros_per_mtok": srv.prices.input_micros_per_million,
            "out_micros_per_mtok": srv.prices.output_micros_per_million,
            "micros_per_yuan": srv.prices.micros_per_yuan,
        },
    }
    return JSONResponse(content=body, headers=contract.headers(quota=decision.snapshot))


@app.get("/v1/audit")
async def read_audit(
    limit: int = 50,
    offset: int = 0,
    claims: Claims = Depends(require_perm(Permission.AUDIT_READ)),
    srv: Server = Depends(get_srv),
) -> JSONResponse:
    decision = await _throttle(
        srv, "audit", key=srv.limits.key_for("audit", sub=claims.sub),
        actor=claims.sub, role=claims.role,
    )
    rows = await srv.audit._backend.rows()  # noqa: SLF001 - 只读端点，本模块内部访问
    report = await srv.audit.verify_chain()
    start = max(0, offset)
    window = rows[start:start + max(0, limit)]
    items = []
    for position, row in enumerate(window, start=start):
        item = dict(row)
        # 逐行给结论：断点之前的行仍然可信，之后的都不可信
        item["chain_ok"] = (
            report.ok if report.first_bad_index is None else position < report.first_bad_index
        )
        items.append(item)
    body = {
        "items": items,
        "total": len(rows),
        "limit": limit,
        "offset": offset,
        "chain": {"ok": report.ok, "checked": report.checked},
    }
    return JSONResponse(content=body, headers=contract.headers(quota=decision.snapshot))


@app.get("/v1/audit/export")
async def export_audit(
    request: Request,
    since: Optional[float] = None,
    until: Optional[float] = None,
    claims: Claims = Depends(require_perm(Permission.AUDIT_READ)),
    srv: Server = Depends(get_srv),
) -> StreamingResponse:
    """整份导出（NDJSON）。能读台账 ≠ 能把整条链带走，故限 admin。"""
    # D88：审计员能看单页，不给「把整份台账拷走」的权限——数据量级不同
    if claims.role != "admin":
        raise _fault(403, contract.CODE_PERMISSION_DENIED, "只有 admin 可以导出台账")

    if since is not None and until is not None and since >= until:
        raise _fault(400, contract.CODE_INVALID_REQUEST, "since 必须早于 until", param="since")

    decision = await _throttle(
        srv, "audit", key=srv.limits.key_for("audit", sub=claims.sub),
        actor=claims.sub, role=claims.role,
    )

    # 先取快照上界：meta 的条数与末行指纹只覆盖到这一刻，边写边来新行也不会让 meta 说谎
    upper = await srv.audit.snapshot_id()
    # 待补行没有链值，混进导出件会让对方在那一行必然失败（且看起来像篡改）
    pending = await srv.audit.pending()
    # 条数与首尾指纹一次查完（D161）：不必先把行全读进内存才能写 meta
    counts = await srv.audit.export_meta(since=since, until=until, upper_id=upper)
    meta = audit_export.build_meta(
        rows_count=counts["count"],
        first_row_hash=counts["first_row_hash"],
        last_row_hash=counts["last_row_hash"],
        since=since,
        until=until,
        pending=pending,
    )

    await _record_export(
        srv, claims=claims, request=request,
        rows_count=counts["count"], since=since, until=until,
    )

    generated = int(time.time())
    headers = contract.headers(quota=decision.snapshot)
    headers["Content-Disposition"] = f'attachment; filename="audit-{generated}.ndjson"'
    rows = srv.audit.stream_rows(since=since, until=until, upper_id=upper)
    return StreamingResponse(
        _export_body(rows=rows, meta=meta),
        media_type=audit_export.EXPORT_MEDIA_TYPE,
        headers=headers,
    )


async def _export_body(*, rows, meta):
    """逐行产出；meta 先算好，行边读边发（D161：十万行也不把进程撑爆）。"""
    async for line in audit_export.iter_export_lines_async(rows=rows, meta=meta):
        yield (line + "\n").encode("utf-8")


async def _record_export(
    srv: Server, *, claims: Claims, request: Request, rows_count: int, since, until
) -> None:
    """导出记一行台账：谁、导了多久的窗、导了多少。

    这里**不用** fail-closed 那条路——导出已经产出并要开始回字节，
    此时因审计写不进去把 200 变 5xx，等于惩罚一个正当的合规动作。
    """
    window = []
    if since is not None:
        window.append(f"since={since:g}")
    if until is not None:
        window.append(f"until={until:g}")
    try:
        await srv.audit.append(
            actor=claims.sub,
            role=claims.role,
            action="audit.export",
            model="-",
            prompt=",".join(window) or "全量",
            output=f"{rows_count} 行",
            tokens_in=rows_count,
            tokens_out=0,
            filter_verdict="audit.export",
            status=200,
            client_ip=_client_host(request),
            request_id=f"export-{uuid4().hex[:12]}",
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("导出操作未能记入台账：%s", exc)


@app.get("/v1/audit/verify")
async def verify_audit(
    after_id: int = 0,
    claims: Claims = Depends(require_perm(Permission.AUDIT_VERIFY)),
    srv: Server = Depends(get_srv),
) -> JSONResponse:
    decision = await _throttle(
        srv, "audit_verify", key=srv.limits.key_for("audit_verify", sub=claims.sub),
        actor=claims.sub, role=claims.role,
    )
    # after_id 左开续验（D165）：第一段末尾把 last_id 带回去，第二段从它之后接着验。
    report = await srv.audit.verify_chain(after_id=after_id or None)
    body = {
        "ok": report.ok,
        "checked": report.checked,
        "first_bad_index": report.first_bad_index,
        "first_bad_id": report.first_bad_id,
        "reason": report.reason,
        "message": report.message,
        # 本段验到哪一行：续验就把这个数填回 after_id
        "last_id": report.last_id,
        # 库里的链自洽，不代表账都到齐了：还有多少条停在本地待补（D57）
        "pending": await srv.audit.pending(),
    }
    return JSONResponse(content=body, headers=contract.headers(quota=decision.snapshot))


# ---------------------------------------------------------------- 内部工具
def _extract_content(raw: Dict[str, Any]) -> str:
    try:
        return str(raw["choices"][0]["message"]["content"] or "")
    except (KeyError, IndexError, TypeError):
        return ""


async def _refund_safe(srv: Server, charge: str, amount: int) -> None:
    """退补失败只告警：账本缺陷不能把已经成功的业务响应变成 500。

    入参是**凭据号**而不是计量键：共享账本里同一主体有多台副本在写，
    只有凭据号能指回「当初扣在哪一格」。
    """
    if amount <= 0 or not charge:
        return
    try:
        await limit.await_maybe(srv.limiter.refund(charge, amount))
    except Exception as exc:  # noqa: BLE001
        log.warning("用量退补失败（%s, %d）：%s", charge, amount, exc)


async def _settled_quota(
    srv: Server, key: str, endpoint: str
) -> Optional[limit.LimitSnapshot]:
    """收尾后重新读账本：响应头要反映真实剩余，而不是预扣那一刻的剩余。"""
    try:
        req_limit, token_limit = srv.limits.of(endpoint)
        return await limit.await_maybe(
            srv.limiter.peek(key, req_limit=req_limit, token_limit=token_limit)
        )
    except Exception:  # noqa: BLE001
        return None


async def _attach_quota(srv: Server, exc: BaseException, key: str, endpoint: str) -> None:
    """错误响应也要带六头：额度是端点属性，不因为这次失败就消失。"""
    if not isinstance(exc, _ContractFault):
        return
    snapshot = await _settled_quota(srv, key, endpoint)
    if snapshot is None:
        return
    headers = dict(exc.headers or {})
    headers.update(contract.headers(quota=snapshot))
    exc.headers = headers


def _client_host(request: Optional[Request]) -> Optional[str]:
    """连接对端地址。不读 X-Forwarded-For 之类客户端可伪造的代理头（D46）。"""
    if request is None or request.client is None:
        return None
    return request.client.host


async def _record_throttle(
    srv: Server, *, endpoint: str, actor: str, role: str, kind: str
) -> None:
    """429 留痕：只记维度，不记正文——被刷时台账不能随攻击量膨胀。"""
    try:
        await srv.audit.append(
            actor=actor,
            role=role,
            action=f"{endpoint}.ratelimited",
            model="",
            prompt="",
            output="",
            tokens_in=0,
            tokens_out=0,
            status=429,
            filter_verdict=f"rate_limited:{kind}",
            full_text=False,
        )
    except Exception as exc:  # noqa: BLE001 - 限流是保护层，记账失败不改变 429
        log.warning("限流留痕写入失败（%s）：%s", endpoint, exc)


def _quota_error(decision: limit.LimitDecision) -> HTTPException:
    """429 + Retry-After + 额度六头。命中的维度剩余为 0，另一维度仍是真实剩余。"""
    if decision.kind == limit.KIND_TOKENS:
        code = contract.CODE_TOKEN_QUOTA_EXCEEDED
        message = f"token 额度已用尽，请 {decision.retry_after} 秒后重试"
    else:
        code = contract.CODE_RATE_LIMIT_EXCEEDED
        message = f"请求过于频繁，请 {decision.retry_after} 秒后重试"
    exc = _fault(429, code, message)
    headers = {contract.RETRY_AFTER_HEADER: str(decision.retry_after)}
    snapshot = decision.snapshot
    if snapshot is not None:
        # 命中的维度剩余必须是 0：被拒时不记账，snapshot 里的 remaining
        # 还停在「这一笔没扣」的样子，直接透出去客户端会以为还有额度。
        if decision.kind == limit.KIND_TOKENS:
            snapshot.token_remaining = 0
        else:
            snapshot.req_remaining = 0
        headers.update(contract.headers(quota=snapshot))
    exc.headers = headers
    return exc


async def _throttle(
    srv: Server,
    endpoint: str,
    *,
    key: str,
    actor: str,
    role: str,
    tokens: int = 0,
) -> limit.LimitDecision:
    """端点首行：先收过路费再看货（判定早于过滤、审计与上游）。"""
    decision = await limit.enforce(srv.limiter, srv.limits, endpoint, key, tokens=tokens)
    if decision.allowed:
        return decision
    await _record_throttle(
        srv, endpoint=endpoint, actor=actor, role=role, kind=decision.kind
    )
    raise _quota_error(decision)


async def _audit_or_503(srv: Server, **kw) -> Dict[str, Any]:
    claims = kw.pop("claims")
    note = kw.pop("verdict_note")
    action = kw.pop("action", "chat")
    try:
        return await srv.audit.append(
            actor=claims.sub,
            role=claims.role,
            action=action,
            filter_verdict=note,
            **kw,
        )
    except Exception as exc:  # noqa: BLE001
        raise _fault(
            503,
            contract.CODE_AUDIT_UNAVAILABLE,
            f"审计不可用，请求已中止（fail-closed）：{type(exc).__name__}: {exc}",
        ) from exc


async def _audit_safe(srv: Server, **kw) -> None:
    """用于「本来就要返回 4xx/5xx」的路径：审计再失败也不能把 401 变成 503。"""
    try:
        await _audit_or_503(srv, **kw)
    except HTTPException:
        pass
