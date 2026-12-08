# Design — gateway-weighted-routing

## Context

`ModelRouter.plan` 现在只回答「要不要 bf16」，`RouteDecision.endpoint` 由它派生；
上游注册表按端点名索引。要加权重，最小改动是在「规则未指定端点」这一支上再分一次流，
而不是重写路由。

## Goals / Non-Goals

**Goals**：按比例分流、租户粘性、规则绝对优先、失败暴露、配置可解释。

**Non-Goals**：热更新、任意多端点、影子双跑、自动故障切换、按 token 加权。

## Decisions

1. **规则先判，权重兜底**。`plan()` 保持「阈值/结构化 → bf16」不变；当这些条件都不满足时，才用权重在 awq 与 bf16 之间选址。这样上一轮的九条路由场景原样成立。
2. **粘性用 `sha256(sub)` 取模**，不用随机数：确定性让「同一租户同一侧」与「演示可复现」同时成立，也不需要保存会话状态。
3. **桶号与累计权重比较**：把权重归一成整数区间（如 90/10 → [0,90) 与 [90,100)），桶号落在哪个区间就走哪个端点。归一由总和完成，允许写 `9/1`。
4. **bf16 未配置则权重归零**：装配期掩码，避免「权重选中一个没有地址的端点」这种运行期惊喜。
5. **失败不切换**：沿用既有 502 分支，只把端点名与地址放进消息。灰度期最该看见的就是新端点的错误率。
6. **理由文本承载权重来源**：`X-Gateway-Route-Reason` 已是 channel，不再加新头。

## Data Model

```text
Weights = {"awq": 90, "bf16": 10}          # 原始配置
Ranges  = [("awq", 0, 90), ("bf16", 90, 100]]  # 归一后的闭开区间
Bucket  = int(sha256(sub.encode()).hexdigest()[:8], 16) % 100
Endpoint = 区间包含 Bucket 的那个
```

不落库：权重是部署事实，台账已有实际端点，记权重也无法复现（重启即变）。

## Rule Boundary Attachment

| 规则 | 挂载点 | 为什么挂这里 |
|---|---|---|
| 规则优先 | `ModelRouter.plan` 首段 | 已有判定顺序，不新增第二处 |
| 权重选址 | `plan` 的默认分支 | 只有「规则没说」时才需要权重 |
| bf16 未配置归零 | 装配期 | 运行期再判会散落多处 |
| 失败不切换 | 既有 502 分支 | 唯一出错出口 |

## Interface & Implementation Mapping（界面与实现映射）

- 配置 → `ROUTE_WEIGHTS` → `gateway/router/weights.py::parse_weights` → `RouterPolicy.weights`。
- 选址 → `ModelRouter.plan(RouteRequest(sub=...))` → `RouteDecision.endpoint` → 既有 `srv.upstreams[...]`。
- 观测 → 理由文本进 `X-Gateway-Route-Reason`（已 percent-encode）。

## Risks / Trade-offs

| 风险 | 应对 |
|---|---|
| 单租户流量不均 | 明写：单租户看是偏的，全体看才准；这是粘性的代价 |
| 权重需重启 | 与阈值同风格；热更新会引入「两套事实」 |
| 失败率上升被误读为故障 | 监控按端点看，文档写明灰度期预期 |
| 哈希碰撞导致分布偏离 | 40 次演示只能证近似；真实验证看端点计数 |
| 配置写错静默全走 awq | 启动告警 + 理由头不含权重命中 |

## Migration Plan

1. 备份 `gateway/`、`tests/`、`tools/`、`scripts/`、`docs/`。
2. 先加权重解析与单测（不影响既有路由），再接 `plan` 的默认分支。
3. 回滚：覆盖目录重启；`ROUTE_WEIGHTS` 不配即回到上一轮行为。
4. 验收：全量测试、验证脚本、演示脚本全绿；场景 14 统计接近 90/10。

## Open Questions

- 是否需要按 token 数而非请求数加权（当前按请求）。
- 是否要把权重写进导出件/台账（当前不写，理由见上）。
- 多副本端点（`awq-2`）是否值得做——要先解决地址推导与理由头的端点命名。
