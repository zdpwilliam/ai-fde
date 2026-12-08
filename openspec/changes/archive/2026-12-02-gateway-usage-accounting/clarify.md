## Decisions（决策结论）

| 编号 | 决策点 | 结论 |
|---|---|---|
| D64 | 输入 token 的权威来源 | **上游 `usage.prompt_tokens` 优先，缺则回落估算**（输出侧早已是真值，输入侧一直在用自报或字数估） |
| D65 | 客户端自报 `prompt_tokens` 的去向 | **只当限流预扣专用**；台账与响应一律用结算值；上游缺 usage 时退自报、再缺才估算 |
| D66 | 用量来源怎么存 | 台账**新增 `tokens_source` 列**（`upstream` / `estimate`），与输出用量一起照常**参与行哈希**（原方案为「排除哈希」，实施期更正，见文末） |
| D67 | 网关要不要算钱 | **只记原子量**（prompt / completion），不算钱、不算成本 |
| D68 | 要不要用量查询端点 | **不加**，用 `GET /v1/audit` 过滤（台账是权威表） |
| D69 | 结算粒度 | 只记原子量；三种换算口径留在 `analysis/cost_model.py`，网关不搬 |
| D70 | spec 里「估算值」声明 | 「用量口径」需求整条 **MODIFIED** 为「真值优先、估算兜底 + 台账标来源」 |
| D71 | 上游没返回 usage 时 | **估算 + 标 `estimate`**，服务不降级 |
| D72 | 流式中途断开、无末帧 usage | **按已收字数估 + 标 `estimate`**（与 D71 同口径） |
| D73 | 来源要不要进响应头 | **不加头**，来源只进台账（响应头已有七个） |

### 问题与意图

现状：`gateway/main.py:467` 的输入用量是 `body.prompt_tokens`（客户端自报）或 `_estimate_tokens(prompt)`（字数估）；
而输出侧 `_chat_once` 已取上游 `usage.completion_tokens`、`_stream_body` 也从末帧 `usage` 取。也就是说
**上游返回的 `usage.prompt_tokens` 从未被使用**，「不可结算」的缺口不在算法，而在一个已经躺在响应里没人捡的字段。

意图：让用量数据本身可辨真假——真值就是真值，估算就明写估算，对账人能据此判断这一行能不能直接入账。

### 范围与边界

- **纳入**：`gateway/main.py`（采集与结算）、`gateway/usage.py`（新，纯结算函数）、`deploy/pg/init/01-audit.sql`（加两列）、
  `gateway/audit/store.py`（新字段）、`deploy/pg/init/01-audit.sql`（建表列 + 迁移语句）、`tests/`（新测试 + 旧行兼容 + 两形态断言）、
  `tools/fake_upstream.py`（「不给 usage」模式）、`tools/demo_flow.py`（场景 11）、三份 `docs/`、`scripts/verify.sh`。
- **排除**：`analysis/cost_model.py`（离线三口径换算器不动）、`gateway/limit/`（预扣逻辑本身不变，只是喂给它的数换个说法）、
  `bench/client/stream.py`（不消费用量）。

### 落位

- 结算判定放在**新模块 `gateway/usage.py`** 的纯函数里，不写进 `main.py` 的两个分支——两形态（非流式 / 流式末帧）必须走同一判定，
  否则「等价路径结论不一致」是必然的。
- `_prepare_chat` 算出的 `tokens_in` 继续存在，但语义收窄为**预扣专用**；结算值等上游返回后再定。
- 台账新字段由 `AuditLog.append` 接收；`compute_row_hash` 的排除集扩一项。

### 接口细节

- `tokens_source` 取值**只有两种**字符串：`upstream` / `estimate`，不设第三种。
- **混算整条标 `estimate`**：上游只给了 `completion_tokens` 而没给 `prompt_tokens`（或反之）时，整条记为估算——
  一个真一个估却标 `upstream`，会让整本账看起来可信。
- `GET /v1/audit` 的 `items` 元素多一个键；`GET /v1/audit/verify` 不变；响应体 `usage` 仍是三个字段，**一个键都不动**。
- 流式：末帧 `usage` 同时带 `prompt_tokens` 与 `completion_tokens`（`include_usage` 已开），故两条路径同结论。

### 质量门

`compileall` 通过；`pytest` 全绿（含旧台账验链兼容）；`scripts/verify.sh` 十段 + 新增形状检查；`scripts/demo.sh` 十一场景。

### 关联面

- 上游用量来源：`gateway/main.py:551`（非流式）、`:808`（流式末帧）。
- 台账写入：`gateway/audit/store.py::AuditLog.append` 的 `tokens_in`/`tokens_out` 两个参数。
- 哈希计算：`gateway/audit/chain.py::compute_row_hash` —— **不改**，保持 `_NON_HASHED = {row_hash, id}`。
- 建表：`deploy/pg/init/01-audit.sql`。
- 文档三处：「用量口径」承诺在 `docs/README.md` 缺口 6、`docs/02-compliance-lab.md` §4.5、`docs/00-decisions.md`。

## Users & Scenarios（用户与场景）

- **对账人**：想知道这一行的 token 数能不能直接入账。看到 `upstream` 可以，看到 `estimate` 就要按估算处理。
- **运维**：升级后既有台账必须仍然验链通过——不能为了加一列让历史账「自证有罪」。
- **演示观众**：同一条链路演示两次，一次走上游真值、一次走向估算，台账里一眼看出区别。

## Related-Surface Survey（关联场景清点）

| 消费面 | 位置 | 代码证据 | 本 change 是否动作 |
|---|---|---|---|
| 非流式用量采集 | `gateway/main.py:551` | `usage = raw.get("usage") or {}` / `tokens_out = int(usage.get("completion_tokens") or 0)` | **改**：同时取 `prompt_tokens` |
| 流式用量采集 | `gateway/main.py:808` | `usage = chunk.get("usage") or {}` | **改**：同时取 `prompt_tokens` |
| 输入用量预估 | `gateway/main.py:467` | `body.prompt_tokens if ... else _estimate_tokens(prompt)` | **改语义**：收窄为预扣专用 |
| 台账写入 | `gateway/audit/store.py::append` | 参数 `tokens_in` / `tokens_out` | **加参数** `tokens_source` |
| 哈希输入 | `gateway/audit/chain.py:_NON_HASHED` | `frozenset({"row_hash", "id"})` | **不改**：哈希按「每行自己的键」算，旧行没有新键天然兼容 |
| 建表脚本 | `deploy/pg/init/01-audit.sql` | 实际只有 `prompt_tokens` 列（`tokens_out` 被丢弃） | **加两列** `tokens_out` / `tokens_source` + 迁移语句 |
| 契约快照 | `tests/fixtures/contract_snapshot.json` | 只锁字段名与类型 | **不动**（形状未变） |
| 文档承诺 | `docs/README.md` 缺口 6 | 「`prompt_tokens` 仍是字符粗估」 | **改写** |

## 字段归属结论（Field Placement）

| 字段 | 归属 | 理由 |
|---|---|---|
| `usage.prompt_tokens` / `completion_tokens` / `total_tokens` | 仅 `POST /v1/chat/completions`（非流式全量、流式末帧） | 形状不变，只换取值口径 |
| 台账 `tokens_source` | 仅台账，经 `GET /v1/audit` 的 `items` 元素暴露 | 对账人要用；不进响应体（会破标准形状）、不进响应头（头已七个） |

## Architecture Direction

用户已确认（本轮）：方案摘要以普通消息呈现后，用户在确认选项中选「确认，按这份摘要写六件套」。
摘要核心：**输入用量不再靠猜，上游说多少就是多少；拿不到才估，且台账永远写明哪个是估的。**
否决的替代方案：网关本地跑分词器（破零新增依赖 D22，且 Qwen 的 tokenizer 与 tiktoken 本就不一致）、保持现状（「可结算」目标不可达）。

## Authoring Tier

standard —— 单模块新增 + 一个表字段 + 两条采集路径，但涉及哈希链兼容与既有 spec 承诺改写。

## 执行边界

```yaml
task_groups:
  - id: G1
    name: 结算判定与台账字段
    allowed_paths:
      - gateway/usage.py
      - gateway/main.py
      - gateway/audit/chain.py
      - gateway/audit/store.py
      - tests/test_usage.py
      - tests/test_audit.py
  - id: G2
    name: 端点装配、演示与文档
    allowed_paths:
      - gateway/
      - scripts/
      - tests/
      - tools/
      - docs/
      - deploy/
```

## Initial Capabilities

`gateway-usage-accounting`（新建）+ `gateway-chat-contract`（MODIFIED「用量口径」一条需求）。

## 实施期更正（2026-12-02）

两处与原方案不同，均已告知用户并获确认：

1. **D66 的「排除哈希」改为「照常参与哈希」**。原理由（新增一列会让历史台账全崩）经实测不成立：
   `compute_row_hash` 的输入是 `{k: v for k, v in row.items() if k not in _NON_HASHED}`，**按每行自己的键**算，
   旧行没有新键就不参与，`verify_chain` 照常通过。排除反而让「把 `estimate` 改标成 `upstream`」
   这种最有动机的篡改无法被发现，还要给哈希链永久加一个列集合例外。
2. **补 `tokens_out` 落库**。`AuditLog.append` 一直收 `tokens_out` 参数却没写进行里，建表脚本也只有
   `prompt_tokens`——输出用量被静默丢弃。没有它，「可结算」无从谈起，因此本 change 一并修掉。
