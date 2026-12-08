## Why

网关的「用量」现在一半是真、一半是猜：输出侧取上游 `usage.completion_tokens`，输入侧却用客户端自报或字数估算，
而上游返回的 `usage.prompt_tokens` **从来没被用过**（`gateway/main.py:551` 只取 `completion_tokens`）。
这让「用量」这项数据在账上无法区分真假——同样一行 `tokens_in=37`，可能是模型服务说的，也可能是字数除出来的。

演进路线上写的是「用量从估算升级为可结算，需先解决分词器口径」。勘察后的结论是：**不需要分词器，只需要把已经送到手边的真值捡起来**。

## What Changes

1. 输入用量改为上游真值优先（两条路径：非流式响应的 `usage`、流式末帧的 `usage`），取不到才回落估算。
2. 台账新增 `tokens_out` 与 `tokens_source` 两列（后者取 `upstream` / `estimate`），两者跟其它字段一样参与行哈希；旧行不含这两个键，因哈希按每行自己的键计算而不受影响。
3. 客户端自报的 `prompt_tokens` 收窄为「调上游之前先扣额度」这一件事。
4. 「用量口径」这条 spec 承诺从「一律估算」改为「真值优先、估算兜底、来源可查」。
5. 演示补一场：同一条链路两次，一次上游给用量、一次不给，台账里看得出区别。

## Related Surface（关联场景）

| 场景 | 位置 | 动作 |
|---|---|---|
| 非流式采集 | `gateway/main.py:551` | 同时取 `prompt_tokens` |
| 流式采集 | `gateway/main.py:808` | 同时取 `prompt_tokens` |
| 预扣预估 | `gateway/main.py:467` | 语义收窄，行为不变 |
| 台账写入 | `gateway/audit/store.py::append` | 增 `tokens_source` 参数，并把此前被丢弃的 `tokens_out` 一并落库 |
| 哈希排除集 | `gateway/audit/chain.py:_NON_HASHED` | **不改**（实施期更正） |
| 建表 | `deploy/pg/init/01-audit.sql` | 加 `tokens_out` / `tokens_source` 两列 + 迁移语句 |
| 文档承诺 | `docs/README.md` 缺口 6 / `02-compliance-lab.md` §4.5 / `00-decisions.md` | 改写 |
| 契约快照 | `tests/fixtures/contract_snapshot.json` | **不动**（形状未变） |

## 契约变更点（Contract Changes）

| 端点 | 字段 | 变更 | 兼容性 |
|---|---|---|---|
| `POST /v1/chat/completions`（非流式） | `usage.prompt_tokens` | 取值从「自报或估算」改为「上游真值优先」 | 键名与类型不变 |
| `POST /v1/chat/completions`（流式末帧） | 同上 | 同上 | 同上 |
| `GET /v1/audit` | `items[].tokens_out`、`items[].tokens_source` | **新增**，后者取值 `upstream` / `estimate` | 新增键，旧读取方忽略即可 |
| `GET /v1/audit/verify` | — | 不变 | — |
| 审计台账表 | `tokens_out`、`tokens_source` | **新增两列**，`NOT NULL DEFAULT 0` / `'estimate'` | 需 `ALTER TABLE`；默认值让旧行语义自洽 |

## Implementation Outline（实施逻辑）

1. 先认清现状：输出那两个数是真值，输入那个数是猜的。
2. 让输入也向上游要——两条路径都改，且判定只写一处。
3. 给台账一个「这个数从哪来」的格子。
4. 让这两个格子跟别的字段一样进哈希——实测旧行天然兼容，不需要给哈希开例外。
5. 客户自报的数退居预扣专用。
6. 流式：末帧有就用末帧，断流没收到的按已收字数估。
7. 响应体两个数换成结算值，形状一个键都不动。
8. 文档把「一律估算」改成「真值优先、估算兜底」。
9. 演示跑一遍，两条路都看得见。

## Rule Boundary（规则边界）

| 规则 | 该拦 | 该放的例外 | 判定挂载点 |
|---|---|---|---|
| 真值优先 | 上游给了 `usage` 却仍用估算覆盖它 | 上游只给一半（缺 `prompt_tokens` 或 `completion_tokens`）→ 整条按估算 | `gateway/usage.py::settle_usage` |
| 来源标注 | 估算值被标成 `upstream` | 两值都来自上游才允许标 `upstream` | 同上 |
| 哈希覆盖 | 把新列排除在哈希之外（原方案） | 新列照常参与；旧行没有该键也照常算 | `compute_row_hash` 的「按每行自己的键」语义 |
| 自报值边界 | 自报值进响应体或台账 | 自报值可进预扣 | `_prepare_chat`（预扣）与结算函数（入账）分工 |

**等价路径**：非流式与流式末帧是同一业务意图的两条执行路径，结算结论必须一致——判定写在一个纯函数里，两条路径都调它。

## Capabilities

### New Capabilities

- `gateway-usage-accounting`：用量真值优先、估算兜底、来源可查。

### Modified Capabilities

- `gateway-chat-contract`：MODIFIED「用量口径」——从「一律估算值」改为「真值优先、估算兜底、来源可查」。

## Impact

- 数据：台账多一列；既有 PG 库需 `ALTER TABLE`（脚本内提供迁移语句）。
- 客户端：`prompt_tokens` 不再是「你报多少我记多少」；依赖自报值做账的调用方会对不上。
- 测试：新增结算单测与旧行验链兼容用例；两形态断言各加一条。
- 回滚：去掉采集分支、保留列（默认值 `estimate` 自洽），无破坏性。

## 界面影响声明

无 —— 本仓无前端工程，变更只涉及服务端取值口径与审计表列。

## 拆分边界

不拆。真值采集、来源标注、输出用量落库三件事互为条件：只做采集不标来源，账上分不清真假；
只标来源不记输出用量，结算只有半个数。三者必须同一 change 落地。
