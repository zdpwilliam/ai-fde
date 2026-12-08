# Proposal — gateway-audit-pg

## Why

台账的哈希链、独立验链、导出件、三级降级、计费快照，全都建立在一个事实上：**账写进去之后还在**。
但 `AuditBackend` 目前只有 `InMemoryAuditBackend` 一个实现——进程一重启，链就从头开始，
`prev_hash` 指向一段已经不存在的历史。

这不是「性能优化」，是**前面九个 change 的地基没打**。`deploy/pg/init/01-audit.sql` 早把表、
唯一索引与只追加授权建好了，代码里却没有一行往库里写。

## What Changes

1. 新增 PG 后端：连接池 + 每行一个事务，事务内取链尾、算哈希、插入（D149/D153/D154）。
2. 多副本写入用 `pg_advisory_xact_lock` 串行化，与进程内锁并存（D149）。
3. 幂等插入：`ON CONFLICT (request_id) DO NOTHING RETURNING id`，返回空即「已入链」（D155/D156）。
4. 失败三类分开：连接/超时/池耗尽降级；唯一冲突当成功；语法/类型/权限直接抛（D159）。
5. 读路径独立连接、语句超时 60s；写路径 5s（D166）。
6. 新增 `iter_rows()` 流式读，`rows()` 保留；验链改流式逐行，支持 `after_id` 续验（D161/D163/D165）。
7. 用量汇总下推为一条 SQL 聚合（D164）。
8. 装配：`PG_DSN` 非空即启用 PG，空则内存；池由 lifespan 关闭（D169）。
9. 依赖改 `psycopg[binary,pool]`；新增四个配置键（D168/D172）。
10. 文档：台账 `E19`、README 缺口 20（真库集成测试没跑过）、`docs/02` 补「换介质不换语义」。

## Related Surface

| 位置 | 影响 |
|---|---|
| `gateway/audit/store.py` | `verify_chain` 流式化、`aggregate_usage` 下推、`AuditBackend` 协议扩 `iter_rows`/`find_by_request_id` |
| `gateway/audit/pg.py`（新） | PG 后端本体 |
| `gateway/main.py` | 装配、lifespan 关闭池、验链端点透传 `after_id` |
| `scripts/audit_worker.py` | 补链走 PG backend |
| `scripts/audit_export.py` | 改 `iter_rows()` |
| `deploy/pg/init/01-audit.sql` | 列集合须与白名单一致（verify 检查） |
| `tests/test_audit*.py`、`tests/test_gateway*.py` | 内存后端仍默认；新增假连接单测 + 可选集成测试 |

## 契约变更点

只动 `/v1/audit/verify`：

| 位置 | 变更 | 形状 |
|---|---|---|
| 查询参数 | 新增 `after_id`（可省略） | `?after_id=<int>`，左开：只验 id 更大的行 |
| 响应体 | 新增 `last_id` | `{"ok","checked","first_bad_index","first_bad_id","reason","message","pending","last_id"}` |
| 其余端点 | 不变 | 审计号、导出件、usage 形状一律不动 |

## Implementation Outline（人话）

- 先想清楚：换的是「存到哪」，不是「存什么」。哈希算法、列集合、只追加约束，一个都不动。
- 给「取链尾 + 算哈希 + 插入」找一个不可能被插队的执行位置：数据库事务，而不是应用里的锁。
- 给重复投递留一条幂等的路：插入时声明「已存在就跳过」，用返回的行号判断这次到底写没写。
- 把读和写分开定价：写要快、超时要短；读要稳、超时放宽，否则导出会在第 5 秒被掐死。
- 让验链能一段一段跑：先支持「从某个行号之后继续」，大表才不会一次吃满内存。
- 把失败分成三堆：暂时连不上（往下退）、重复了（当成功）、写错了（大声报）。
- 最后用假连接把 SQL 形状与错误分类测死，再留一组「有真库才跑」的集成测试。

## Rule Boundary

| 规则 | 该拦 | 该放的例外 | 判定挂载点 |
|---|---|---|---|
| 写入串行 | 两个副本同时改链尾 | 只读查询、导出、验链 | `PgAuditBackend.insert` 的事务 |
| 幂等 | 同一 `request_id` 写两次 | `request_id` 为空（屏幕外请求） | 唯一索引 + `ON CONFLICT` |
| 降级 | PG 连不上/超时/池满 | 唯一冲突（是成功，不是失败） | `insert` 的异常分类 |
| 读写超时 | 读路径沿用 5s 写超时 | 导出/验链（60s） | 两个独立的连接构造函数 |

**等价执行路径**：内存后端与 PG 后端都经 `AuditLog.append` → `_degrade`；
补链两条路径（worker 的 `commit_queued`、启动重放）都必须走同一个 `_commit_spooled`，
不允许任何一条自己算哈希。

## Capabilities

- `gateway-audit-persistence`（新增）
- `gateway-audit-api`（修改：验链续验）

## Impact

- 正向：重启不再丢账；多副本可安全扩容；导出与验链能吃大表。
- 代价：写入被事务与建议锁串行化，吞吐上限由库决定；跨机多一次 RTT。
- 未覆盖：真库行为（类型、索引、锁语义）本机无法验证。

## 界面影响声明

无 —— 本仓无前端工程；`prototype/index.html` 为无界面声明。客户端可见变化只有
`/v1/audit/verify` 多一个可选参数与一个响应字段。

## 拆分边界

不拆分。介质替换必须与读路径、脚本、建表脚本一致性检查同一 change 落地，
否则中间态会出现「写进库了但验链还在读内存」。
