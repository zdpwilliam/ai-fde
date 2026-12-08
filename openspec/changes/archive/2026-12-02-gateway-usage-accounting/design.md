## Context

`gateway/main.py` 里输入用量一直是「客户端自报或字数估」，输出用量自「契约切换」起就是上游真值。
上游 `usage` 在非流式响应体与流式末帧里都有（`stream_options.include_usage` 已开），但 `prompt_tokens` 从未被读。
引入台账新列会碰到哈希链：`compute_row_hash` 把「整行去掉 `row_hash` 与 `id`」全部字段拼进摘要。

## Goals / Non-Goals

- **目标**：用量可结算（真值优先、估算可辨）；旧台账仍验链通过；响应体形状零变更。
- **非目标**：网关内计价；新增用量查询端点；改用本地分词器；为「上游 usage 是否可信」做二次校验（做不到）。

## Decisions

### 决策 1：真值优先、估算兜底

**选择**：两条路径都先读上游 `usage`，缺才估算。

**为什么**：真值本来就在响应里，捡它零成本零依赖；自己跑分词器要新增 `tokenizers` 与模型词表（破 D22），
而且 Qwen 的 tokenizer 与 tiktoken 本就不一致，自算出来的数既不是上游的数、也不是客户预期的数。

**替代方案**：① 本地分词器 —— 破零依赖且口径第三种；② 维持现状 —— 「可结算」目标不可达。

### 决策 2：新列照常参与哈希（实施期更正）

**选择**：`_NON_HASHED` 保持 `{row_hash, id}` 不变；`tokens_out` 与 `tokens_source` 跟其它行字段一样进摘要。

**为什么**：原方案打算把 `tokens_source` 排除在哈希之外，理由是「哈希输入含全部行字段，新增一列就会
让升级前的每一行都验不过」。实施时实测（构造旧行与新行各一行重算摘要）发现前提不成立：
`compute_row_hash` 的输入是 `{k: v for k, v in row.items() if k not in _NON_HASHED}`，
**按每行自己的键**计算——旧行没有新键，验链时也不把新键算进去，旧链天然可验。
排除既无必要，又会让「把 `estimate` 改标成 `upstream`」这种最有动机的篡改变成看不见的事，
还要给「哈希链列集合」永久加一条例外。

**代价**：无。唯一差别是旧行少了两个键，而那正是它们写入时的真实状态。

**替代方案**：① 排除该列（原方案）—— 放弃对来源标注被改写的检测；② 不加列、把来源塞进
`filter_verdict` —— 污染判定语义，查询要拆字符串。

### 决策 3：自报值降级为预扣专用

**选择**：`body.prompt_tokens` 只喂给限流预扣，不进台账、不进响应。

**为什么**：限流必须在调上游**之前**就知道量，这是它唯一不可替代的用途；而入账必须用可核对的数。

**替代方案**：上游缺 usage 时退用它 —— 已采纳为兜底顺序（上游 → 自报 → 字数估）。

### 决策 4：网关不算钱、不加端点、不加头

**选择**：只记两个原子量。

**为什么**：价格是商务参数、会变，算进台账就要重算历史；`analysis/cost_model.py` 已有三口径换算器；
台账已是权威表且支持分页；响应头已有七个（三个旁证 + 三个额度 + `Retry-After`），再加会稀释。

### 决策 5：混算整条标估算

**选择**：只有 `prompt_tokens` 与 `completion_tokens` **都**来自上游时才标 `upstream`。

**为什么**：一个真一个估却标 `upstream`，会让对账人相信整行而其中一半是猜的。宁可整条保守。

## Data Model

```
audit_log（PostgreSQL，`deploy/pg/init/01-audit.sql`）
+ tokens_out     integer NOT NULL DEFAULT 0
+ tokens_source  text    NOT NULL DEFAULT 'estimate'   -- 'upstream' | 'estimate'

内存台账（InMemoryAuditBackend）：行是 dict，无需改结构，append 时带上该键即可
```

排除集保持 `_NON_HASHED = {"row_hash", "id"}`：新列照常进哈希，旧行因不含该键而天然兼容。

## Rule Boundary Attachment

| 规则 | 判定挂载点 | 为什么挂这里 |
|---|---|---|
| 真值优先 / 混算保守 | `gateway/usage.py::settle_usage` | 两条采集路径都走它，结论不可能不一致 |
| 哈希覆盖 | `gateway/audit/chain.py::compute_row_hash` | 哈希输入的唯一出口；「按每行自己的键」这条语义本身就是兼容性的来源 |
| 自报值边界 | `_prepare_chat`（预扣）与 `settle_usage`（入账）分工 | 一处管「事前估算」，一处管「事后结算」 |

## Interface & Implementation Mapping

| 需求 | 实现位置 |
|---|---|
| 用量优先采用上游真值 | `gateway/main.py` 两处采集 + `gateway/usage.py` |
| 用量来源进台账且不破坏既有链 | `gateway/audit/store.py::append`、`chain.py::_NON_HASHED`、建表脚本 |
| 自报值只用于预扣 | `_prepare_chat` 与 `settle_usage` 的调用边界 |

## Risks / Trade-offs

| 风险 | 缓解 |
|---|---|
| 某些上游代理会在 `usage` 里填估算值，网关无法分辨 | 文档写明「上游真值」= 上游自报，网关不做二次校验；风险登记 |
| 既有 PG 库未加列，写入会失败 | 建表脚本内附迁移语句；内存 backend 不受影响 |
| 依赖自报值的客户端对不上账 | `00-decisions.md` 变更记录明写语义变化 |
| 混算整条标估算导致 `upstream` 占比偏低 | 可接受：保守方向，不会把估的当真的 |

## Migration Plan

1. 新库：建表脚本已含该列。
2. 既有库：`ALTER TABLE audit_log ADD COLUMN tokens_out integer NOT NULL DEFAULT 0;`
   与 `ALTER TABLE audit_log ADD COLUMN tokens_source text NOT NULL DEFAULT 'estimate';`（脚本内以注释形式提供）。
3. 回滚：去掉采集分支即可；列保留，默认值 `estimate` 使语义自洽。

## Open Questions

- 真实 vLLM 在半包/断流下 `usage` 的到达率如何？（现有实验里只有伪上游，未测真服务）
- 要不要把「`estimate` 占比」做成指标？本仓无 metrics 端点，暂不做。
- `prompt_tokens` 的自报通道是否该在文档里标为「仅压测与预扣」并逐步废弃？（留待下一轮）
