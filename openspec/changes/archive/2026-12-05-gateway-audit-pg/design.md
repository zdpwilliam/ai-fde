# Design — gateway-audit-pg

## Context

`AuditBackend` 协议只有三个方法：`last_hash`、`insert`、`rows`（外加可选的 `find_by_request_id`）。
`AuditLog.append` 的语义是「取链尾 → 算哈希 → 插入」，并用 `asyncio.Lock` 串行。
`deploy/pg/init/01-audit.sql` 已建好表、唯一索引与只追加授权，但没有任何代码连它。

约束：既有测试 449 项全部默认内存后端；本机无 docker，无法起 PG。

## Goals / Non-Goals

**Goals**：重启不丢账；多副本不分叉；重复投递幂等；大表可验、可导出、可汇总；失败可分类。

**Non-Goals**：分库分表；审计库读写分离集群；跨地域复制；把 spool/队列的逻辑搬进库；
`/metrics` 端点；替换 `scripts/audit_verify.py` 的离线校验（它是独立工具，不连库）。

## Decisions

### 1. 连接池，而不是每请求一个连接

psycopg 的连接建立包含 TCP、认证、参数协商，压进请求路径会让 p95 抖动。用 `psycopg_pool`
的 `AsyncConnectionPool`，min=1、max=5、`open=False` + 首次使用时 `open()`（懒连接，D150）。
池获取超时 1 秒（D167）——超过它就该走降级，而不是排到一个早已超时的请求后面。

### 2. 事务 + 建议锁，而不是两次查询

```sql
SELECT pg_advisory_xact_lock(20261203);          -- 常量锁键，随事务结束释放
SELECT row_hash FROM audit_log ORDER BY id DESC LIMIT 1;
INSERT INTO audit_log (...) VALUES (...)
  ON CONFLICT (request_id) DO NOTHING RETURNING id;
```

三条语句在**同一个事务**里（D154）。第一次 `SELECT` 与 `INSERT` 之间没有任何窗口——
锁由事务持有，第二个副本会阻塞在 `pg_advisory_xact_lock` 上。这把锁只影响写入，
读路径（导出、验链）不受影响。

### 3. 幂等用唯一索引，不用「先查后插」

`ON CONFLICT (request_id) DO NOTHING RETURNING id` 一条语句同时回答「写没写」与「行号」。
先查后插是两次往返，且并发下仍要靠唯一索引兜底（D155）。返回空 → 已入链 → 回填已存在行的
`id`（用 `find_by_request_id` 再取一次，仅此一次额外往返）。

空 `request_id` 不受约束（索引带 `WHERE request_id <> ''`）。

### 4. 失败分类

| 异常来源 | 处理 |
|---|---|
| `PoolTimeout`、`OperationalError`（连接/超时/断开） | 抛 `AuditWriteError` → 三级降级 |
| `UniqueViolation` | 视为已入链，返回已存在行号 |
| `ProgrammingError`、`DataError`、`InsufficientPrivilege` | 抛 `AuditWriteError`，**日志 error 级别**，不降级 |

第三类为什么也抛 `AuditWriteError`：`AuditLog._degrade` 只认这一个类型；但我们**不把它当
「可降级」处理**——在 `_degrade` 里对 `fatal=True` 的异常直接重抛（新增一个属性区分），
避免「列名写错」被 spool 吃掉、账反复失败而真因不可见（D159）。

### 5. 读路径独立连接

导出、验链、汇总各建一条 `AsyncConnection`（`statement_timeout=60000`），用完即关。
不复用池：低频管理动作不值得第二个池，也不会抢占写连接（D166）。

### 6. 流式读取

`iter_rows(*, since=None, until=None, after_id=None)` 用服务端游标（`conn.cursor(name=...)`）
逐行 yield；`rows()` 在 PG 后端下内部调用它并 `list()`（保持既有调用方不变）。
`verify_chain` 改为消费 `iter_rows`，内存只留 `prev_hash`（D163）。

## Data Model

不改表结构。写入列白名单（D158）：

```
ts, request_id, actor, role, action, model,
prompt_tokens, tokens_out, tokens_source,
prompt_sha256, prompt_excerpt, output_sha256,
filter_verdict, status, client_ip,
cost_micros, price_in_micros, price_out_micros, cost_status,
prev_hash, row_hash
```

`ts` → `datetime`（`timestamptz`）；`client_ip` 空串 → `NULL`（列可空）；其余原样。
`prompt_text` / `output_text` 仅在 `full_text=True` 时写入（列存在于建表脚本）。

## Rule Boundary Attachment

| 规则 | 挂载点 | 为什么在这里 |
|---|---|---|
| 写入串行 | `PgAuditBackend.insert` 的事务 + 建议锁 | 唯一能跨进程生效的位置 |
| 幂等 | 唯一索引 + `ON CONFLICT` | 数据库层，绕不过去 |
| 降级 | `AuditLog._degrade`（既有） | 三级容器的唯一入口，不新增分叉 |
| 读写超时 | 两个连接构造函数 | 一处写、一处读，不共享默认值 |

## Interface & Implementation Mapping

| 文件 | 改动 |
|---|---|
| `gateway/audit/pg.py`（新） | `PgAuditBackend(dsn, *, pool_min, pool_max, connect_timeout_ms, statement_timeout_ms)`：`start()/close()`、`last_hash`、`insert`、`rows`、`iter_rows`、`find_by_request_id`、`aggregate_usage`、`_read_conn()` |
| `gateway/audit/store.py` | `verify_chain(*, after_id=None)` 流式 + 返回 `last_id`；`aggregate_usage` 优先委派 backend；`AuditBackend` 协议加 `iter_rows` |
| `gateway/main.py` | `build_server` 按 `PG_DSN` 建后端（懒启动）；lifespan 关闭；`verify_audit` 透传 `after_id`、响应加 `last_id` |
| `scripts/audit_export.py` | 改 `iter_rows()` |
| `scripts/audit_worker.py` | 后端可注入（默认内存），文档写明接 PG 的方式 |
| `tests/test_audit_pg.py`（新） | 假连接：SQL 形状、列白名单、错误分类、幂等回填、流式读取、读连接超时 |
| `tests/test_audit_pg_integration.py`（新） | `PG_DSN` 存在才跑，否则 skip |
| `scripts/verify.sh` | 台账 `E19`、`PG_DSN` 被读取、列白名单与建表脚本一致、阈值同步 |

## Risks

| 风险 | 缓解 |
|---|---|
| 建议锁键冲突到别的应用 | 锁键用固定大整数并在文档标注；同一库只服务本服务 |
| 大事务阻塞写入 | 每行一事务、语句 5s 超时；导出走独立读连接 |
| 列白名单与建表脚本漂移 | `verify.sh` 比对两侧列集合，漂移即失败 |
| 真库行为未验证 | 集成测试 + README 缺口 20 明写 |
| 首连慢导致首个请求降级 | 懒连接 + 首次 `open()` 带超时；日志 warning |

## Migration Plan

1. 部署侧先在 `.env` 填 `PG_DSN`，其余四键用默认。
2. 首次启动会建池并懒连接；连不上时账降级到队列/本地，服务不中断。
3. 存量内存台账不迁移（本来就没有可迁移的东西）；新账从当前链尾开始，`prev_hash` 为 GENESIS。
4. 回滚：清空 `PG_DSN` 即回内存后端；已写入库的行不受影响。

## Open Questions

- 建议锁键是否需要可配置（多租户共用一套 PG 时）——当前按「一套库只服务本服务」处理。
- 是否需要给 `prompt_excerpt` 建全文索引以便审计员搜索——与本 change 无关，留待后续。
- `psycopg_pool` 在 Windows 下的事件循环兼容性未在本机验证（无库）。
