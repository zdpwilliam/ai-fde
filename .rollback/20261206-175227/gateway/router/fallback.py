"""AWQ ↔ BF16 回退路由（决策 B4/B5）。

为什么需要回退：A100 不支持 FP8，主链路用 AWQ-4bit 吃显存与吞吐；但
- 结构化输出（json_schema / tools）在 AWQ 的量化 kernel 上偶发约束违反率上升；
- 长上下文（> max-model-len=8192）AWQ 实例直接装不下。

是否真的回退成立，要由实验数据说话（T18 报告里会填「约束违反率」与「截断率」两列）。
在数据出来之前，路由策略保持保守：宁可慢，不要错。
"""

from dataclasses import dataclass, field

from gateway.router.endpoints import ENDPOINT_AWQ, ENDPOINT_BF16
from gateway.router.weights import RouteWeights, pick_endpoint

__all__ = [
    "ENDPOINT_AWQ",
    "ENDPOINT_BF16",
    "RouterPolicy",
    "RouteRequest",
    "RouteDecision",
    "ModelRouter",
]

# 端点名就是上游注册表的键（D74）：路由判定与选址共用同一组字符串，
# 免得两处字面量各写一遍、拼错了还静默降级。

@dataclass(frozen=True, slots=True)
class RouterPolicy:
    threshold_tokens: int = 8192
    json_schema_to_bf16: bool = True
    tools_to_bf16: bool = True
    # 归一化后的权重表（D140）：只在「规则没说话」时生效
    weights: RouteWeights = field(default_factory=RouteWeights)
    # bf16 是否真的配了地址（D143）：没配就把它的权重按 0 处理，而不是分流到 502
    allow_bf16: bool = True


@dataclass(frozen=True, slots=True)
class RouteRequest:
    tokens_in: int
    has_json_schema: bool = False
    has_tools: bool = False
    # 计量主体：加权分流按它做稳定哈希（D137）
    sub: str = ""

    def __post_init__(self) -> None:
        if self.tokens_in < 0:
            raise ValueError("tokens_in 不能为负")


@dataclass(frozen=True, slots=True)
class RouteDecision:
    use_bf16: bool
    reason: str
    # 是否由规则（长上下文 / 结构化输出）判定。加权分流只对「都行」的请求生效，
    # 否则权重会把装不进 AWQ 的请求拉回去（D139）。
    by_rule: bool = False

    @property
    def endpoint(self) -> str:
        return ENDPOINT_BF16 if self.use_bf16 else ENDPOINT_AWQ


class ModelRouter:
    def __init__(self, policy: RouterPolicy | None = None) -> None:
        self._policy = policy or RouterPolicy()

    def plan(self, req: RouteRequest) -> RouteDecision:
        p = self._policy
        # 边界取严格大于：tokens_in == threshold 时 AWQ 正好装得下，回退纯属浪费
        if req.tokens_in > p.threshold_tokens:
            return RouteDecision(
                True,
                f"长上下文: {req.tokens_in} > {p.threshold_tokens} tokens，AWQ 实例窗口装不下",
                True,
            )
        if req.has_json_schema and p.json_schema_to_bf16:
            return RouteDecision(
                True, "结构化输出: 带 json_schema，走 BF16 规避量化 kernel 约束违反", True
            )
        if req.has_tools and p.tools_to_bf16:
            return RouteDecision(
                True, "结构化输出: 带 tools，走 BF16 规避量化 kernel 约束违反", True
            )
        # 规则都没命中：交给权重（都行的时候怎么分）。未启用权重则照旧走 AWQ。
        if p.weights.enabled and req.sub:
            picked = pick_endpoint(p.weights, req.sub, allow_bf16=p.allow_bf16)
            if picked == ENDPOINT_BF16:
                return RouteDecision(
                    True,
                    f"加权分流: 主体 {req.sub!r} 落在 bf16 区间"
                    f"（权重表 awq={p.weights.share(ENDPOINT_AWQ)}"
                    f" / bf16={p.weights.share(ENDPOINT_BF16)}）",
                )
            if picked is not None:
                return RouteDecision(
                    False,
                    f"加权分流: 主体 {req.sub!r} 落在 awq 区间"
                    f"（权重表 awq={p.weights.share(ENDPOINT_AWQ)}"
                    f" / bf16={p.weights.share(ENDPOINT_BF16)}）",
                )
        return RouteDecision(False, "常规请求: 走 AWQ-4bit")
