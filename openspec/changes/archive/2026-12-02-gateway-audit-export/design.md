# design — 审计导出与独立验链

## Context

台账已经有哈希链：每行带 `prev_hash` 与 `row_hash`，`row_hash = sha256(prev_hash + 行内除 id/row_hash 外的全部键值规范化 JSON)`。`_NON_HASHED = {row_hash, id}` 是唯一的排除集。

链的正确性目前只能由 `GET /v1/audit/verify` 回答，而这个接口要求：服务在线、调用方有 `audit:read`。于是「台账有没有被动过」这个问题，答案的独立性为零。

## Goals / Non-Goals

**Goals**

1. 导出一份**自证完整**的文件（首行说明条数与首尾指纹）。
2. 第三方用一个**零依赖脚本**复算，得到与我方一致的结论。
3. 导出行为本身进台账。
4. 既有 `GET /v1/audit` 与 `GET /v1/audit/verify` 形状一个字都不动。

**Non-Goals**

1. 不做增量同步/订阅（导出是拉取，不是推送）。
2. 不做格式加密或签名（签名需要密钥托管，属于另一类问题；本轮只保证「内容未被替换」）。
3. 不导出待补队列（它们没有链值，D99）。
4. 不改数据库结构。

## Decisions

### 决策 1：全列原样，不许脱敏

哈希链的输入是**整行**（除 `id`/`row_hash`）。任何字段裁剪都会让复算断在那一行——这不是策略选择，是数学约束。因此导出件必然带正文（当 `full_audit_text` 开启时），**导出件按敏感数据管理**是随之而来的操作要求，不是可以商量的偏好。

反过来看：如果为了「外发安全」而脱敏，第三方只能验出「这行存在且链没断」，验不出「内容没被换掉」——那正是我们要证明的东西。

### 决策 2：meta 行走第一行，而不是旁文件

一份文件、一次拷贝、一个结论。旁文件方案在真实交接里必然出现「只拷走了数据、没拷走清单」。

代价：用 `jq` 一类的工具直接处理时需要先跳首行（`tail -n +2`）。这个代价我们接受，因为它的收益是「文件自己会说话」。

### 决策 3：读来源只有主库

导出只从主库读，不碰 spool。理由：spool 里的行还没有 `prev_hash`/`row_hash`，掺进导出件会让第三方在那一行必然失败，而失败原因与「篡改」不可区分——这是最坏的一种歧义。待补条数通过 meta 的 `pending` 告知，让对方知道「还有多少账没进这条链」。

### 决策 4：验链脚本与本项目零耦合

`scripts/audit_verify.py` 自带一份 `compute_row_hash` 的等价实现，并显式 import 白名单校验（见下）。它不 import `gateway.audit.chain`——因为一旦 import，对方就必须拷走整个项目才能验，「独立」就变成了形式上的。

两份实现的漂移风险是真实的，缓解手段有两条：
- 脚本注释里写明「与 `gateway/audit/chain.py` 等价，改一处必须同步改另一处」；
- `tests/test_audit_export.py` 里有一条**等价性测试**：同一批行，用两边各算一次，结果必须逐一相等。这条测试是防漂移的唯一机器保障。

### 决策 5：流式写出，逐行 flush

`StreamingResponse` 逐行 yield。行从 `iter_rows` 惰性读出，内存占用与台账规模无关。

同时这也带来一个语义后果：导出期间若有新行写入，导出件可能包含也可能不包含它们——meta 的 `count`/`last_row_hash` 由**实际写出的行**决定，而不是导出开始时查询的总数。两者必须一致，否则自证失效。

### 决策 6：导出记一行台账，但不写正文

`action="audit.export"`、`filter_verdict="audit.export"`、`model=""`、`tokens=0`。记的是「谁、什么时候、导了哪段」，不记导出的内容（那本身就是台账，重复存一份毫无意义且放大风险）。

副作用：导出会让台账增长一行，导出件的末行指纹因此可能落后于台账尾部。这不影响验链（链仍自洽），但要在文档里说清「导出件是那一刻的快照」。

## Data Model

导出件（NDJSON）：

```
{"format_version":1,"generated_at":1764700000.0,"filter":{"since":null,"until":null},"count":3,"first_row_hash":"...","last_row_hash":"...","pending":0}
{"id":1,"ts":...,"request_id":"...","actor":"u","role":"tenant-user","action":"chat","model":"...","prompt_tokens":10,"tokens_out":12,"tokens_source":"upstream","prompt_sha256":"...","prompt_excerpt":"...","output_sha256":"...","filter_verdict":"clean","status":200,"client_ip":"127.0.0.1","prev_hash":"000...0","row_hash":"..."}
```

字段语义与台账行完全一致；meta 行只在此文件内出现。

## Rule Boundary Attachment（判定挂载点）

| 规则 | 挂载点 | 为什么不是别处 |
|---|---|---|
| 仅 admin 可导出 | 端点函数首行 | 早于读表，避免「先读出数据再拒绝」的浪费与泄露时机 |
| 不许裁列 | `export_rows` 的**唯一**序列化出口 | 只有一个出口，就没有第二个地方能偷偷过滤字段 |
| 待补行不导出 | 读来源（只取主库迭代器） | 靠「事后过滤」不可靠；不读就无从漏出 |
| 左闭右开 | 参数校验 | 与 `since >= until` 的拒绝同一处，语义集中 |

## Interface & Implementation Mapping

| 需求 | 实现位置 |
|---|---|
| 导出件形状与自证完整 | `gateway/audit/export.py::build_export()`（生成 meta + 记录流）、`gateway/main.py::export_audit()`（端点） |
| 独立验链结论 | `scripts/audit_verify.py::main()` |
| CLI 与端点共用实现 | `scripts/audit_export.py` 调 `export_to_file()`，端点调 `export_rows()`，二者共享 `build_meta()` |
| 导出入台账 | 端点内 `_audit_or_503(action="audit.export", ...)` |

## Risks / Trade-offs

| 风险 | 缓解 |
|---|---|
| 两份 `compute_row_hash` 漂移 | 等价性测试（同一批行两边各算一次）+ 双向注释提醒 |
| 导出件含正文 → 外泄面 | 只给 admin；文档标注按敏感数据管理；不提供匿名下载链接 |
| 大表导出拖慢数据库 | 流式 + 按 `id` 升序；分页由调用方用 `since`/`until` 切 |
| 导出期间台账增长导致 `count` 与实读不一致 | meta 由**实际写出的行**决定，写完才写 meta？——不可行（meta 在第一行）。改为：先取快照边界（`last_id`），只导出到该边界，meta 与之一致 |
| 验链脚本被误认为「官方签名」 | 文档明确：它证明「内容未被替换」，不证明「来源可信」 |

## Migration Plan

无数据库变更。新增端点与脚本，旧端点不动。回滚 = 整目录恢复 `.rollback/<时间戳>/`。

## Open Questions

1. 导出件要不要额外的**签名**（用项目私钥签 meta 的哈希）？本轮不做——签名引入密钥托管与轮换问题，属另一类。
2. 是否需要「导出任务」概念（大批量导出转后台、给下载链接）？当前是全量流式，十万行以内可接受；百万行级需要后台任务，届时再改。
3. 第三方若只拿到某一时段的导出件，能否证明「这段时间之外没有记录」？不能——这是导出件的固有边界，需配合 meta 的 `pending` 与上一件末行指纹共同说明。文档要写清。
