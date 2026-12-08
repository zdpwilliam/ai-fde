# clarify — 审计导出与独立验链

> 本文件记录**动笔前访谈的结论**。用户对方案摘要的原话确认：「确认这份摘要」（m01764）。
> 决策编号承接前几轮：D74–D85 属多上游选址，本次从 D86 起。

## Decisions

| 编号 | 决策点 | 结论 | 理由（为什么不是别的） |
|---|---|---|---|
| D86 | 导出件形态 | NDJSON：每行一条完整记录 | 与本地待补文件同构、可流式写、可 grep、可逐行复算；CSV 的转义一旦出错就毁行，而验链按行算哈希——毁一行等于整件验不过；单行 JSON 数组必须整份载入内存，与 D93 冲突 |
| D87 | 导出入口 | HTTP 端点 + CLI 复用同一实现 | 端点给在线系统自助取、CLI 给审计员离线跑；两者共用一个导出函数，避免两条路各写一遍、口径迟早分叉 |
| D88 | 导出鉴权 | admin 独占 | 「在线查看」与「批量拿走」是两件事：auditor 的 `audit:read` 是前者；不新增独立权限，因为权限表扩面要动授权矩阵测试，而目前只有一个真实 admin 帐号 |
| D89 | 自证完整 | 首行 meta 行 | 单文件自证，拷走一份就行；旁文件 `.manifest.json` 容易只拷走一个，而丢的恰好是自证那份 |
| D90 | 离线验链 | 新增纯标准库脚本 `scripts/audit_verify.py` | 不依赖本服务、不依赖 PG、不依赖项目内其它模块，可整份拷给对方；复用 `GET /v1/audit/verify` 与「不依赖本服务在线」直接冲突 |
| D91 | 跨件接续 | 靠 meta 行：后件首行 `prev_hash` 应等于前件 meta 的末行 `row_hash` | meta 行已含首尾指纹与条数，接续检查是它的一次读取，不需要额外机制 |
| D92 | 导出字段 | 全列原样（含正文，若已落库） | 第三方要独立复算 `row_hash`，缺列即断；脱敏子集只能验「这行存在」，验不了「内容没被换」 |
| D93 | 大表导出 | 流式逐行写出 | 台账是最长的一张表，一次载入就是定时炸弹；流式下客户端还能边下边校验 |
| D94 | 导出入账 | 记一行 `action="audit.export"`，不写正文 | 「谁在什么时候导走哪段」是合规事实；不写正文与「429 不留正文」同一取向 |
| D95 | 算法说明 | 不单独出文档，写进脚本模块注释 + `docs/02` 一节 | 文档与脚本分开放，对方一定只拿一个 |
| D96 | spec 归属 | 并入 `gateway-audit-api` | capability 数不该随端点线性增长；该 capability 的 Purpose 本就是「审计对外可核验」，导出与独立验链是它的第三个面 |
| D97 | 导出过滤 | 默认全量，可选 `since`/`until`（左闭右开） | 合规导出几乎总按期间要；左闭右开避免相邻两次导出在边界行上双计 |
| D98 | 格式版本 | meta 行带 `format_version: 1` | 将来改格式时，老脚本能明确拒绝，而不是算出一堆假结论 |
| D99 | 待补行 | **不导出**，meta 单独记 `pending` 条数 | 推断：待补记录没有 `prev_hash`/`row_hash`，混进去第三方验到那里必然失败 |
| D100 | `id` 列 | 导出带上 | 推断：`id` 在 `_NON_HASHED` 里，带上不影响复算；对方对账需要行序锚点 |

**D99/D100 是推断而非提问**，因为它们是「验链要成立」的直接推论，不是可选项。若你不同意，这两条会改变导出件结构。

## Users & Scenarios

| 角色 | 场景 |
|---|---|
| 合规审计员 | 每季度导出一份台账，交给第三方机构核验「这段时间的留痕没被动过」 |
| 客户安全团队 | 把导出件和验链脚本一起拷回自己的环境，不连我们的服务也能复算 |
| 平台管理员 | 排障时按时间段导出，定位「某次请求为什么被拦」 |
| 实施工程师 | 演示「第三方拿走了文件，也验不出问题」 |

## Related-Surface Survey（关联场景清点）

| 位置 | 现状 | 本次是否动 |
|---|---|---|
| `gateway/audit/store.py` | `append` 写行、`replay` 补录；行已含 `prev_hash`/`row_hash` | 只读，不加导出方法（导出逻辑放 `gateway/audit/export.py`，便于 CLI 复用） |
| `gateway/audit/chain.py` | `compute_row_hash` 纯函数、`_NON_HASHED = {row_hash, id}` | 不动；验链脚本必须是它的**等价实现**，不 import 它 |
| `gateway/audit/spool.py` | 待补行无链值，`pending()` 计条数 | 不动；导出时读 `pending` 填 meta |
| `gateway/main.py` | `read_audit` / `verify_audit` 已在 `/v1/audit*` | 新增第三个端点，复用同一鉴权模式 |
| `gateway/auth/tokens.py` / `gateway/rbac` | 有 `audit:read`，无导出权限 | 不加权限（D88），端点直接要求 `admin` 角色 |
| `tests/test_gateway.py` | 有审计查询/验链用例 | 需要加 admin-only 与导出形状用例 |
| `scripts/` | `audit_replay.py` 已有 CLI 风格可参照 | 新增 `audit_export.py`（CLI）与 `audit_verify.py`（验链） |
| `docs/02-compliance-lab.md` | §4.7 讲审计宕机 | 新增「导出与独立验链」一节 |
| `deploy/pg/init/01-audit.sql` | 表结构含 `row_hash`/`prev_hash` | 不动 |

## 字段归属：导出件 meta 行

| 字段 | 归属 | 理由 |
|---|---|---|
| `format_version` | 导出件首行（meta） | 格式演进时老脚本要能拒绝 |
| `generated_at` | 导出件首行（meta） | 判断「这份文件有多旧」 |
| `filter`（`since`/`until` 回显） | 导出件首行（meta） | 事后要能复现同一次导出的范围 |
| `count` / `first_row_hash` / `last_row_hash` | 导出件首行（meta） | 自证完整：条数与首尾指纹 |
| `pending` | 导出件首行（meta） | 告诉对方「还有多少账没进这条链」 |

## Architecture Direction

用户对方案摘要的确认（m01764）确立了三个不可让渡的方向：

1. **导出件必须能独立验证**，因此全列原样、不许脱敏——这是哈希链的约束，不是偏好；
2. **验链工具必须能整份拷走**，因此只依赖标准库、不 import 本项目；
3. **导出本身要留痕**，导出的动作进台账。

## Authoring Tier

标准档：clarify + proposal + spec + design + tasks + prototype 声明页；`scripts/check_spec.py` 与 `scripts/verify.sh` 均须通过。

## 执行边界

```yaml
task_groups:
  - id: G1
    name: 导出件与验链工具
    scope: [gateway/audit/, scripts/, tests/]
  - id: G2
    name: 端点装配与文档
    scope: [gateway/, tests/, docs/, .env.example, scripts/verify.sh]
```

## Initial Capabilities

`gateway-audit-api`（MODIFIED 方向：新增导出件形状与独立验链结论两条需求，不改既有三条）。
