# proposal — 审计导出与独立验链

## Why

哈希链做到了「篡改无法静默」，但只有**我们自己的服务**能验：`GET /v1/audit/verify` 要求调用方在线、且有 `audit:read` 权限。演进路线里那句「台账可导出并支持第三方独立验链，不依赖本服务在线」至今没有实现——结果是每次对账，对方的结论都只能建立在「相信我们跑的那个接口」上。

这不是缺功能，是缺**独立性**。审计的价值恰在于「我方不在场时，对方也能得出结论」。

## What Changes

1. 新增 `GET /v1/audit/export`：admin 独占，流式返回 NDJSON，带 `Content-Disposition` 文件名。
2. 导出件首行是 meta 行：`format_version` / `generated_at` / `filter` / `count` / `first_row_hash` / `last_row_hash` / `pending`。
3. 其后每行一条完整记录，**全列原样**（含正文，若已落库），不做脱敏、不做字段裁剪。
4. 支持 `since` / `until`（左闭右开），默认全量；导出件**不含**补录队列里尚未接链的待补行（D99）。
5. 新增 `scripts/audit_export.py`：CLI 导出，与端点共用同一个导出函数（D87）。
6. 新增 `scripts/audit_verify.py`：纯标准库验链，读 NDJSON、逐行复算、报首坏行，支持跨件接续检查（D91）。
7. 导出动作本身记一行台账：`action="audit.export"`、`filter_verdict="audit.export"`，不写正文（D94）。
8. `GET /v1/audit/verify` 与 `GET /v1/audit` 的形状**不变**。

## Related Surface（关联场景）

| 位置 | 影响 | 处理 |
|---|---|---|
| `gateway/audit/store.py` | 导出需要按时间范围与稳定顺序读行 | 新增只读方法 `iter_rows(since=None, until=None)`，不改变 `append`/`replay` 语义 |
| `gateway/audit/chain.py` | 验链脚本是它的等价实现 | 不 import；脚本自带一份同样逻辑，并在注释里写明「与 `chain.py` 等价，改一处必须同步改另一处」 |
| `gateway/main.py` | 新端点 + admin 判定 | 复用 `require_role` 模式；端点与 chat 共享同一限流表（`audit` 端点桶） |
| `gateway/rbac/__init__.py` | 需要「仅 admin」判定 | 若无现成谓词，读 `claims.role == "admin"`；不新增权限枚举（D88） |
| `tests/test_gateway.py` | 三个新用例 | admin-only、导出头与末行哈希、since/until 边界 |
| `tests/test_audit.py` | 导出件与链的一致性 | 导出→验链全通过；篡改一行后验链失败 |
| `scripts/verify.sh` | 交付物清单与一致性检查 | 加两个脚本与导出端点形状检查 |
| `docs/02-compliance-lab.md` | 新增一节 | 「导出与独立验链」：对方怎么验、我方怎么留痕 |
| `docs/README.md` | 已知缺口 | 补一条：导出件含正文，按敏感数据管理 |
| `docs/00-decisions.md` | 决策台账 | 新增 E15（导出必须全列且可离线验）与变更记录行 |

## 契约变更点（逐端点逐字段）

**新增端点** `GET /v1/audit/export`

| 项 | 值 |
|---|---|
| 鉴权 | 仅 `role == "admin"`；非 admin → 403 `permission_error` / `permission_denied` |
| 查询参数 | `since`（可选，epoch 秒，含）、`until`（可选，epoch 秒，不含）；两者可单用 |
| 成功响应 | `200`，`Content-Type: application/x-ndjson; charset=utf-8`，`Content-Disposition: attachment; filename="audit-<generated_at>.ndjson"` |
| 响应体 | 第 1 行 meta 对象；其后每行一条记录对象；**无**结束标记行（与 chat 的 `[DONE]` 不同——文件末尾即结束） |
| 失败响应 | 走统一错误层：403 `permission_denied`、400 `invalid_request`（`param="since"` 或 `"until"`，非数字或 `since >= until`）、503 `audit_unavailable` |
| meta 字段 | `format_version:int` / `generated_at:float` / `filter:{since?,until?}` / `count:int` / `first_row_hash:str|null` / `last_row_hash:str|null` / `pending:int` |
| 记录字段 | 与台账行**完全一致**：`id` / `ts` / `request_id` / `actor` / `role` / `action` / `model` / `prompt_tokens` / `tokens_out` / `tokens_source` / `prompt_sha256` / `prompt_excerpt` / `output_sha256` / `filter_verdict` / `status` / `client_ip` / `prev_hash` / `row_hash`，以及开启全文时的 `prompt_text` / `output_text` |

**不变端点**：`GET /v1/audit`、`GET /v1/audit/verify` 的响应形状与语义一律不动（回归用例守着）。

**字段归属**：导出件的所有字段都只属于「导出端点」；meta 行是导出件内部结构，不进任何其它响应。

## Implementation Outline（实施逻辑，人话）

1. 先从台账里按时间读出要导的行，顺序必须稳定（按 `id` 升序，因为链是按插入序串的）。
2. 首行写说明书：格式版本、生成时间、过滤条件、条数、首条与末条的指纹、还有多少账没补录。
3. 每行原样写出，不挑字段——少一列，对方的复算就断。
4. 边读边写，不在内存里攒。
5. 导出这个动作本身记一行台账，只记谁、什么时候、导了哪段。
6. 给第三方一个只有标准库的验链脚本：它逐行复算，第一个对不上的地方就停，并报出是哪一行。
7. 若对方把一次导出拆成多份，脚本能检查「后一份的第一行前任指纹，是不是前一份末行的指纹」。
8. 最后把「导出件带正文、按敏感数据管理」写进文档与决策台账。

## Rule Boundary（规则边界）

| 规则 | 该拦 | 该放的例外 | 判定挂载点 |
|---|---|---|---|
| 仅管理员可导出 | 任何非 admin 主体的导出请求 | 无（演示与运维都用 admin） | 端点首行，早于读台账 |
| 导出不许裁列 | 任何试图按字段白名单输出的实现 | 无——脱敏与独立验链互斥 | 导出函数内部单一出口 |
| 待补行不进导出件 | 尚未接链的记录 | 已补录的记录（它们已进主库） | 读来源仅主库，不读 spool |
| 时间范围左闭右开 | `since >= until` 的区间 | 只给 `since`、只给 `until`、都不给 | 参数校验，早于读表 |

**等价执行路径**：端点与 CLI 必须走同一个导出函数——若两者各写一遍，「端点导出的件能验、CLI 导出的件不能验」这类分叉不会被任何单测发现。测试同时覆盖两条入口。

## Capabilities

- `gateway-audit-api`（ADDED 两条需求：导出件形状与自证完整、独立验链结论）

## Impact

- 代码：`gateway/audit/export.py`（新）、`gateway/audit/store.py`（加只读迭代器）、`gateway/main.py`（新端点）、`scripts/audit_export.py`（新）、`scripts/audit_verify.py`（新）
- 测试：`tests/test_audit_export.py`（新）、`tests/test_gateway.py`（补用例）
- 文档：`docs/00-decisions.md`、`docs/02-compliance-lab.md`、`docs/README.md`、`scripts/verify.sh`
- 不涉及：数据库结构、既有端点形状、限流与过滤语义

## 界面影响声明

无 —— 本仓无前端工程。导出是文件下载，不引入任何界面元素。若将来有管理台，导出按钮只是这个端点的调用入口，不改变契约。

## 拆分边界

不拆分。导出、CLI、验链脚本三者若分开做，「同一份文件能否被独立验证」这个唯一判据就无法在同一轮里被证伪。
