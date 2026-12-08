# Design — gateway-billing-settlement

## Context

台账已有 `prompt_tokens` / `tokens_out` / `tokens_source`，用量口径在 `gateway/usage.py` 收口。
缺的是「把它折算成钱」：价格无来源、金额无落点、历史无解释。既有不变量里明确列了
「哈希链列集合」，所以计费列天然不能进链——这不是妥协，而是让「费用可重算」与「链可复算」各自成立。

## Goals / Non-Goals

**Goals**：逐请求可复算的金额；按租户与时间窗可汇总；改价不破坏历史；估算值可计但有标记。

**Non-Goals**：按模型多价目、阶梯价、预付费余额、发票与账期、跨租户分摊、实时扣费。

## Decisions

1. **金额用整数微元**。`price_micros = round(price_yuan × micros_per_yuan)`，`cost_micros = round((prompt×p_in + out×p_out) / 1_000_000)`。四舍五入在最后一刻做一次，避免逐项取整累积偏差。
2. **加权口径不另造公式**：输入价由配置给出，通常设为输出价的 1/4——这就是 weighted 的落地方式；`cost_model.py` 里的 `input_weight` 用于内部成本核算，不参与对客账单。
3. **计费列不进哈希**。理由有二：不变量优先；费用可由用量与快照单价重算，改了也能对账。代价是「费用被改」不产生链证据，已写进 spec 与缺口。
4. **计费点是「推理已发生」的收尾分支**：非流式在拿到上游结果后；流式在收流（含断流兜底）后。两条路径共用同一个计价函数，避免分叉。
5. **`not_billed` 显式落库**，不用「0 元 + 空状态」表达——0 元也可能是一次真实但极短的推理。
6. **汇总是只读聚合**，不建物化视图；数据量上来再谈，先把口径固定。

## Data Model

台账新增四列（`deploy/pg/init/01-audit.sql`）：

| 列 | 类型 | 语义 |
|---|---|---|
| `cost_micros` | `BIGINT NOT NULL DEFAULT 0` | 本次费用，整数微元 |
| `price_in_micros` | `BIGINT NOT NULL DEFAULT 0` | 计费时的输入单价（微元/百万 token） |
| `price_out_micros` | `BIGINT NOT NULL DEFAULT 0` | 计费时的输出单价 |
| `cost_status` | `TEXT NOT NULL DEFAULT 'not_billed'` | `settled` / `estimated` / `not_billed` |

迁移：`ALTER TABLE audit_log ADD COLUMN ...`，与既有迁移注释同格式；旧行取默认值。

汇总索引：`CREATE INDEX idx_audit_actor_ts ON audit_log (actor, ts)`。

## Rule Boundary Attachment

| 规则 | 挂载点 | 为什么挂这里 |
|---|---|---|
| 推理发生才计费 | 两形态各自的收尾分支 | 只有这里有「是否真的产出」的事实 |
| 金额必须整数 | 计价函数出口 | 任何写入路径都经过它 |
| 单价必须快照 | 台账写入前 | 快照与金额必须同源同刻 |
| 计费列不进哈希 | `compute_row_hash` 的排除集 | 排除集是唯一判定处，保持 `{row_hash,id}` 不变 |

## Interface & Implementation Mapping（界面与实现映射）

- `GET /v1/usage` → `gateway/main.py` 新端点 → `gateway/audit/store.py::aggregate_usage` → 台账聚合。
- 计费 → `gateway/billing.py::PriceBook`/`charge` → 两形态收尾 → `AuditLog.append(..., cost=...)`。
- 展示：`cost_yuan` 字符串六位小数，避免 JSON 浮点噪声。

## Risks / Trade-offs

| 风险 | 应对 |
|---|---|
| 费用列不在哈希 → 金额被改无证据 | 明写进 spec 与 README 缺口；对账以「用量×快照单价」重算，重算不一致即异常 |
| 估算计费 → 账单含暂估部分 | `cost_status` 显式标注；对账流程按状态分流 |
| 单表聚合随行数变慢 | `(actor, ts)` 索引；先固定口径，量级问题到时再谈 |
| 价格配置错误 → 0 价照常服务 | 启动告警 + `not_billed` 标记，避免「静默免费」被当成正常 |
| 四舍五入的边界争议 | 只在最终金额取整一次，并在文档写明规则 |

## Migration Plan

1. 备份 `gateway/`、`tests/`、`tools/`、`scripts/`、`docs/`。
2. 先加列（旧行默认值），再上计价函数与两形态接线，最后上汇总端点。
3. 回滚：覆盖备份目录并重启；新增列可保留（旧代码不读它）。
4. 验收：全量测试、验证脚本、演示脚本三条命令全绿；演示场景 13 能打印金额。

## Open Questions

- 真实单价（元/百万 token）待商务确认；代码只要求配置可读。
- 是否需要对同一模型的不同端点给不同单价（当前一套价）——路线图后续。
- 对账周期与出账时点（本 change 只提供按窗口汇总，不做账期）。
