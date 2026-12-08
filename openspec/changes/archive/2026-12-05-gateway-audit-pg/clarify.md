# Clarify — gateway-audit-pg

## 问题意图

台账现在只活在进程内存里：`AuditBackend` 只有 `InMemoryAuditBackend`，`deploy/pg/init/01-audit.sql`
把表、唯一索引与只追加授权都建好了，却没有任何代码往库里写。于是哈希链、独立验链、导出件、
三级降级、计费快照——前面九个 change 攒下的能力，**进程一重启就全没了**。

这一 change 只做一件事：换掉「存到哪」，不换「存什么」。哈希算法、列集合、只追加约束、链语义
一律不动；动的是承载它们的介质。

## 决策表（D148–D172）

| # | 决策点 | 结论 | 理由（为什么不是另一条） |
|---|---|---|---|
| D148 | 连接方式 | **psycopg_pool 连接池** | 每请求新建连接会把 TCP+认证压进 p95；进程级单连接则让一个慢查询阻塞全部写入 |
| D149 | 多副本串行 | **PG advisory lock + 应用锁** | 应用锁只挡同进程，挡不住第二个副本；链一旦分叉，验链与导出件全部作废 |
| D150 | 启动探活 | **懒连接，首次失败进降级** | 与既有 fail-closed 语义一致；启动探活会让演示与 CI 在无库时起不来 |
| D151 | 池默认值 | **min=1 / max=5，连接超时 5s，语句超时 5s** | 本地演示与单机部署够用；扛不住压测流量是调参问题，不是默认值该猜的事 |
| D152 | DSN 来源 | **沿用 `PG_DSN`** | `.env.example` 与 compose 已在用；再多一套拆散键只会让「配了哪套」变成排查项 |
| D153 | 事务边界 | **每行一个事务** | 批量提交会在提交前崩溃时丢掉「已返回 200」的行，而调用方以为账已落定 |
| D154 | 链值原子性 | **同一事务内取链尾并插入** | 两次独立查询之间必然存在窗口；事务 + 建议锁把窗口关掉 |
| D155 | 幂等实现 | **`ON CONFLICT DO NOTHING RETURNING id`** | 一句 SQL 同时回答「写没写」与「行号是多少」；先查后插是两次往返且仍要靠唯一索引兜并发 |
| D156 | `id` 回填 | **`RETURNING id`**（并入 D155） | 响应头 `X-Gateway-Audit-Id` 要靠它，否则永远是 0 |
| D157 | 类型映射 | **显式转换**：`ts` → `timestamptz`、`client_ip` 空串 → NULL、其余原类型 | 全部转字符串会让 `ts` 落不进时间列；靠隐式转换等于把错误留到运行期 |
| D158 | 写入列 | **显式列白名单** | 动态拼键会让将来新增的字段静默丢失或让 INSERT 直接报错；白名单让「加了字段没改这里」当场暴露 |
| D159 | 错误分类 | **三类分开**：连接/超时/池耗尽 → 降级；唯一冲突 → 当已入链；语法/类型/权限 → 直接抛 | 全降级会把「SQL 写错了」藏进 spool，账反复失败而真因不可见 |
| D160 | 就地重试 | **不重试，直接降级** | 链路已有三级降级；就地上重试会与唯一索引、建议锁的交互叠出一堆分支 |
| D161 | 大表读取 | **新增 `iter_rows()` 流式；`rows()` 保留** | 导出与验链复用它；一次性全量在百万行台账上会打满内存 |
| D162 | `find_by_request_id` | **走唯一索引 `LIMIT 1`** | 重投路径每次多一次往返可接受；内存扫描在大表上要全量拉回 |
| D163 | 验链读取 | **随 backend 流式逐行** | 只保留上一行哈希，内存不随行数增长 |
| D164 | 用量汇总 | **下推成 SQL 聚合** | 内存聚合要全表传输；汇总本就是数据库擅长的事 |
| D165 | 断点续验 | **支持 `after_id`（左开）** | 大表一次验不完；导出件已能跨件接续，线上验链也该能分段 |
| D166 | 读写连接 | **读路径独立连接、超时 60s** | 写要求快、超时要短；共用 5s 超时会让大导出必然被掐断 |
| D167 | 池耗尽 | **最多等 1s，超时进降级** | 无限等待会让请求堆积且排到时早已超过客户端超时 |
| D168 | 池依赖 | **`psycopg[binary,pool]`** | 重连与健康检查不用自己写；手写池的错误面远大于一个已装好的包 |
| D169 | 装配开关 | **`PG_DSN` 非空即启用 PG，空则内存** | 与 `AUDIT_QUEUE_URL` 的「地址即开关」一致，零新增开关 |
| D170 | 演示 | **不做演示场景**（本机 docker 不可用），靠集成测试 + verify | 用假连接演「重启后还在」是假证明；要求 docker 会让演示在本机直接失败 |
| D171 | 观测 | **仅结构化日志**（连接失败、池耗尽、慢查询） | 项目 Non-Goal 明确不做 `/metrics`；新增健康端点等于多一套契约 |
| D172 | 配置键 | **`PG_POOL_MIN` / `PG_POOL_MAX` / `PG_CONNECT_TIMEOUT_MS` / `PG_STATEMENT_TIMEOUT_MS`** | 与 `AUDIT_*` 风格一致；JSON 单键会让「哪一个没生效」不可见 |

## 推断项（未追问，理由写在此处）

- **E6 交付项**：台账编号 `E19`、README 缺口 20、`verify.sh` 增加「PG 后端存在且列与建表脚本一致」检查。
  这是本项目每个 change 的固定收尾，不单独占一问。
- **`iter_rows(after_id=...)` 左开**：`after_id` 表示「只取 id 严格大于它的行」，与导出窗的 `since` 左闭右开保持同一套语义。
- **池的释放**：由 FastAPI lifespan 在关闭时 `await pool.close()`，与现有的 worker 任务取消放在同一处。
- **读连接不复用池**：读路径按需建一条 `AsyncConnection`（带 60s 语句超时），用完即关；导出是低频管理动作，不值得为它再维护第二个池。

## 用户与场景

- **审计员**：重启网关后仍能验链、导出、看到 `pending`；这是他第一次能对着一份「进程死过」的台账说话。
- **运维**：PG 连不上时服务不整体停摆，账降级到队列/本地；日志里能看出是哪一类失败。
- **多副本部署者**：两个网关同时写，链仍然是一条，不需要自己保证「只跑一个实例」。

## 关联场景清点（同一 change 内适配）

| 消费点 | 位置 | 受什么影响 |
|---|---|---|
| 台账装配 | `gateway/main.py` 的 `build_server` | `PG_DSN` 非空时换后端；lifespan 关闭池 |
| 验链 | `gateway/audit/store.py::verify_chain` | 改流式逐行；新增 `after_id` |
| 用量汇总 | `gateway/audit/store.py::aggregate_usage` | 下推 SQL（内存后端保留兼容实现） |
| 补链 | `scripts/audit_worker.py` | 走 PG backend 的 `commit_queued` |
| 导出 | `scripts/audit_export.py`、`gateway/main.py` 的导出端点 | 改用 `iter_rows()` |
| 独立验链 | `scripts/audit_verify.py` | 不改（它只读文件，不连库） |
| 建表脚本 | `deploy/pg/init/01-audit.sql` | 列集合必须与白名单一致（由 verify 检查） |
| 既有测试 | `tests/test_audit*.py`、`tests/test_gateway*.py` | 内存后端仍是默认，测试不应被迫连库 |

## 字段归属

`/v1/audit/verify` 新增两个字段，归属与理由见 `specs/gateway-audit-api/spec.md`：

| 字段 | 归属 | 理由 |
|---|---|---|
| `after_id`（查询参数） | 请求 | 续验的起点，客户端自己知道上一次验到哪 |
| `last_id`（响应） | 验链结论 | 客户端据此决定下一次从哪继续；不含任何业务内容 |

## Architecture Direction（用户确认记录）

用户在 2026-12-03 的方案摘要评审中回复「确认」，授权按本摘要写六件套。原文摘要要点：
换介质不换语义；事务内完成取链尾与插入；多副本用库上的锁；读写超时分开；失败三类分开。

## Authoring Tier

`standard`：这是存量系统的介质替换，涉及并发、失败语义与既有契约（审计号、验链形状），
不属于 `small` 的一次性改动。

## 执行边界

```yaml
task_groups:
  - id: g1
    name: PG 后端与读路径
    allowed_directories:
      - gateway/audit/
      - tests/
  - id: g2
    name: 装配、脚本、文档与验收
    allowed_directories:
      - gateway/
      - gateway/audit/
      - tests/
      - scripts/
      - deploy/pg/init/
      - docs/
      - .env.example
      - requirements.txt
```

## Initial Capabilities

`gateway-audit-persistence`（新增）：台账落到 PostgreSQL 后仍满足只追加、可验链、可续验、可聚合。
`gateway-audit-api`（修改）：验链支持 `after_id` 续验并回显 `last_id`。
