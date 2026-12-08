# Clarify — gateway-billing-settlement

## Decisions（决策结论）

| 决策 | 结论 | 理由 | 落点 |
|---|---|---|---|
| D123 计费对象 | 对外租户账单 | 与 4 角色体系一致，`sub` 即租户；内部成本另有 `analysis/cost_model.py` 三口径，不混 | 台账 `actor` 即 `sub` |
| D124 计价口径 | weighted：输入按权重折算 | 与主流厂商记账方式一致；落地方式是「输入单价通常为输出单价的 1/4」，不另造公式 | `BILLING_PRICE_IN` / `BILLING_PRICE_OUT` |
| D125 价目来源与精度 | 三个 env 键（输入价、输出价、微元/元），元/百万 token，整数微元运算 | 与现有 env 驱动配置同风格；整数运算避免 0.1+0.2 类误差 | `gateway/billing.py` |
| D126 落库与哈希 | 台账新增费用与单价列，**不进哈希** | 哈希链列集合是不变量（E 节），改它要重述 spec、重做导出与第三方验链；费用可由用量×单价重算 | `gateway/audit/store.py` + 建表脚本 |
| D127 失败语义 | 推理发生才计 | 输入拦截（400）推理没发生；上游 5xx、审计 503 同样没发生；输出被拦是「生成了但没给看」，仍计 | `gateway/main.py` 两形态 |
| D128 估算行 | 照计，标「暂估」 | 上游长期不报 usage 时若不计，链路永远无法结账；标出来让对账人知道这行不能直接入账 | `cost_status` 列 |
| D129 账单查询 | 加 `GET /v1/usage` 按租户汇总 | 「可结算」必须能被客户看见；只靠导出台账等于没有自助能力 | 新端点 |
| D130 价格版本 | 每行快照当时两个单价 | 改价后旧账仍可复算；只记金额的话，三个月后没人解释得清那笔数字 | 两个单价列 |
| D131 与限流关系 | 保持独立 | 限流用估算值预扣（快），账单用结算后真值（准）；合并会让改价连带改限流行为 | 不改 `gateway/limit/` |
| D132 演示 | demo 新增场景「这次请求花了多少钱」 | 「可结算」是评委必问项，必须肉眼可见 | `tools/demo_flow.py` 场景 13 |
| D133 汇总权限（推定） | 租户只看自己；admin 可指定租户；auditor 403 | 金额属商务敏感，与「能读台账 ≠ 能整份带走」同一条线 | `/v1/usage` |
| D134 金额表示（推定） | 同时给整数微元与字符串元（六位小数） | 机器用整数，人看字符串；JSON 浮点会把 0.1 变成 0.10000000000000001 | 响应体 |
| D135 非法配置回落（推定） | 价格缺失/负数/非数字 → 记告警，按 0 价计并标 `not_billed`，服务照常起 | 计费配置错误不该让整条链路拒绝服务 | `PriceBook` |

## Users & Scenarios（用户与场景）

- **租户**：想知道「这个月我们用了多少、花了多少」，只能看到自己的。
- **财务/商务**：按租户与时间窗核对账单，需要单价快照来解释历史金额。
- **审计员**：能看到用量与哈希链，但看不到金额——金额不是审计证据链的一部分。

## Related-Surface Survey

| 表面 | 位置 | 是否改 | 证据 |
|---|---|---|---|
| 台账写入 | `gateway/audit/store.py` `append` | 改 | 现在是 `prompt_tokens`/`tokens_out`/`tokens_source` 三列 |
| 建表与迁移 | `deploy/pg/init/01-audit.sql` | 改 | 已有 `ALTER TABLE` 迁移注释惯例 |
| 用量结算 | `gateway/usage.py` `settle_usage` | 不改 | 计费只消费它的输出，不重做判定 |
| 非流式计费点 | `gateway/main.py` `_chat_once` | 改 | 结算后立刻算钱 |
| 流式计费点 | `gateway/main.py` `_stream_body` | 改 | 末帧 usage 或断流估算后算钱 |
| 导出 | `gateway/audit/export.py` `record_line` | 不改 | 全列导出，自动带上计费列 |
| 验链 | `scripts/audit_verify.py` | 不改 | 列集合由行自身决定，新列不进哈希 → 旧链仍可验 |
| 限流 | `gateway/limit/` | 不改 | D131 明确独立 |
| 演示 | `tools/demo_flow.py` | 改 | 新增场景 13 |
| 文档 | `docs/00-decisions.md` / `README` / `02` | 改 | 新增 E17 与缺口 17 |

## 字段归属结论（Field Placement）

| 字段 | 归属 | 理由 |
|---|---|---|
| `cost_micros` | 台账列 | 逐请求事实；汇总由它聚合 |
| `price_in_micros` / `price_out_micros` | 台账列 | 改价后旧账可复算 |
| `cost_status` | 台账列 | 实结 / 暂估 / 未计费三态，对账人据此决定能否入账 |
| `cost_yuan` | 仅 `GET /v1/usage` | 展示用字符串，不落库（可由微元换算） |
| 本请求费用 | **不进响应头** | 避免契约头继续膨胀；需要时查汇总 |

## Architecture Direction

计费是台账的**派生列**，不是独立账本：一笔账在「推理发生」那一刻算出，写进同一行；
汇总是对台账的只读聚合。这一方向由用户于 2026-12-03 确认（原话：「确认这份摘要」）。

## Authoring Tier

full

## 执行边界

```yaml
task_groups:
  - id: G1
    name: 计价内核与台账列
    allowed_directories:
      - gateway/
      - tests/
      - deploy/pg/init/
  - id: G2
    name: 汇总入口与全链一致性
    allowed_directories:
      - gateway/
      - tests/
      - tools/
      - scripts/
      - docs/
      - .env.example
```

## Initial Capabilities

- `gateway-billing`
