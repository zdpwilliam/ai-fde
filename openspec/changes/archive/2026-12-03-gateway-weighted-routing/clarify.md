# Clarify — gateway-weighted-routing

## Decisions（决策结论）

| 决策 | 结论 | 理由 | 落点 |
|---|---|---|---|
| D136 灰度维度 | 按权重比例分流 | 只有按比例才叫灰度；白名单是开关，影子双跑成本翻倍且双写审计 | `gateway/router/weights.py` |
| D137 权重载体 | 一个 env 键装 JSON，如 `{"awq":90,"bf16":10}` | 与现有 env 驱动配置同风格；改比重启，不必引入运行期依赖 | `build_server` |
| D138 粘性 | 按 `sub` 稳定哈希落桶 | 同一轮对话不会前后换模型；代价是单租户流量不均，这是可接受的 | 哈希分桶 |
| D139 生效范围 | 只作用于「两条路都走得通」的请求 | 长上下文、结构化输出必须走 bf16，权重不能把它们拉回 awq（否则截断/约束违反） | 规则先判 |
| D140 失败语义 | 不切换，直接 502 | 灰度要暴露新端点的真实错误；偷偷换另一端会把「新端点坏了」掩盖成「一切正常」 | 既有 502 分支 |
| D141 端点注册表 | 仍是 `awq` / `bf16` 两个键 | 表达「先 10% 打到 bf16」已足够；扩多副本要重做具名常量与地址推导 | 不改注册表 |
| D142 观测 | 复用 `X-Gateway-Route` 与 `X-Gateway-Route-Reason` | 契约头不再膨胀；理由里写「权重 90/10 命中」即可定位 | `gateway/contract.py` 不改 |
| D143 生效时机 | 启动读一次 | 与阈值同风格；进程内改 env 本就不生效，每请求重读只是假热更新 | 装配期 |
| D144 演示验证 | 固定 `sub` 集合跑 40 次统计分布 | 用确定性哈希证明「按比例」而不是「碰巧两头各中一次」 | `tools/demo_flow.py` |
| D145 非法权重（推定） | 非整数/负数/全 0 → 告警并全部走默认端点 | 配置错误不该让服务起不来，也不该悄悄 50/50 | `parse_weights` |
| D146 bf16 未配置（推定） | 权重里 bf16 自动归零，理由写「bf16 未配置」 | 与既有运行期降级一致，不制造第二条失败路径 | 装配期掩码 |
| D147 权重归一（推定） | 按总和归一，不要求正好 100 | 允许写 `9/1` 或 `90/10`，人不必凑整数 | `parse_weights` |

## Users & Scenarios（用户与场景）

- **平台运维**：想用真实流量的 10% 验证 bf16 实例，出问题能立刻把权重调回 0。
- **租户**：不感知灰度，但同一轮对话不应中途换模型。
- **审计员**：从理由头与台账能看出某次请求为什么落在 bf16。

## Related-Surface Survey

| 表面 | 位置 | 是否改 | 证据 |
|---|---|---|---|
| 路由判定 | `gateway/router/fallback.py::ModelRouter.plan` | 改 | 现在是「阈值/结构化 → bf16，否则 awq」 |
| 路由请求 | `RouteRequest` | 改 | 需要 `sub` 才能做粘性 |
| 上游注册表 | `gateway/main.py::build_server` | 改 | 按权重掩码 bf16 |
| 理由头 | `gateway/contract.py::headers` | 不改 | 理由文本由调用方给 |
| 失败分支 | `gateway/main.py` 三处 502 | 不改 | 已带端点名与地址 |
| 演示 | `tools/demo_flow.py` | 改 | 新增场景 14 分布统计 |
| 文档 | `docs/00-decisions.md` / `README` / `02` | 改 | 新增 E18 与缺口 18 |

## 字段归属结论（Field Placement）

| 字段 | 归属 | 理由 |
|---|---|---|
| `ROUTE_WEIGHTS` | 配置键 | 不是请求字段，不该进契约 |
| 命中权重桶 | 理由头文本 | 客户端要知道「为什么这次走 bf16」 |
| 权重快照 | **不落台账** | 台账已有实际端点；权重属部署事实，重启即变，记了也无法复现 |

## Architecture Direction

灰度是**路由策略的一个输入**，不是独立网关：规则先判（必须 bf16 的直接走），剩下「两条都走得通」的
才由权重与租户哈希决定。用户于 2026-12-03 确认（原话：「确认这份摘要」）。

## Authoring Tier

full

## 执行边界

```yaml
task_groups:
  - id: G1
    name: 权重解析与分桶内核
    allowed_directories:
      - gateway/
      - tests/
  - id: G2
    name: 装配、观测与演示
    allowed_directories:
      - gateway/
      - tests/
      - tools/
      - scripts/
      - docs/
      - .env.example
```

## Initial Capabilities

- `gateway-weighted-routing`
