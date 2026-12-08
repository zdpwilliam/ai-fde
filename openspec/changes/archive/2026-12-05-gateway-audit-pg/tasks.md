# Tasks — gateway-audit-pg

## 1. PG 后端与读路径

- [x] 1.1 `gateway/audit/pg.py`：`PgAuditBackend`（池、`start/close`、`last_hash`、事务内取尾+建议锁+幂等插入、`rows`/`iter_rows`/`find_by_request_id`/`aggregate_usage`、写读两套超时、失败分类） `[spec:gateway-audit-persistence#台账写入的单事务原子性]` `[spec:gateway-audit-persistence#重复投递的幂等]` `[spec:gateway-audit-persistence#失败分类决定降级还是抛出]`
- [x] 1.2 `gateway/audit/store.py`：`AuditBackend` 协议加 `iter_rows`；`verify_chain(*, after_id=None)` 改流式并返回 `last_id`；`aggregate_usage` 优先委派后端 `[spec:gateway-audit-persistence#流式读取与断点续验]` `[spec:gateway-audit-persistence#用量汇总下推为 SQL 聚合]`
- [x] 1.3 `tests/test_audit_pg.py`：假连接覆盖 SQL 形状、列白名单、幂等回填、三类失败、读写超时参数、流式逐行（内存不随行数增长）
- [x] 1.4 `tests/test_audit_pg_integration.py`：`PG_DSN` 存在才跑（建表→写→验→续验→汇总），否则 `pytest.skip`
- [x] 1.5 质量门：`pytest tests/test_audit_pg.py tests/test_audit.py tests/test_audit_spool.py tests/test_audit_queue.py tests/test_audit_export.py` 通过

## 2. 装配、脚本、文档与验收

- [x] 2.1 `gateway/main.py`：按 `PG_DSN` 装配 PG 后端（懒启动）、lifespan 关闭池、`verify_audit` 透传 `after_id` 并返回 `last_id` `[spec:gateway-audit-api#验链结论形状冻结]` `[spec:gateway-audit-persistence#装配开关与池的释放]`
- [x] 2.2 `scripts/audit_export.py` 改 `iter_rows()`；`scripts/audit_worker.py` 支持注入后端并写明接 PG 的方式
- [x] 2.3 `tests/test_gateway.py`：`after_id` 续验与 `last_id` 断言、`after_id` 越界返回 `checked=0`
- [x] 2.4 文档：`docs/00-decisions.md` 加 `E19` 与变更记录；`docs/README.md` 缺口 20（真库集成测试未在本机跑）；`docs/02-compliance-lab.md` 补「换介质不换语义」
- [x] 2.5 配置与依赖：`.env.example` 加四键与注释；`requirements.txt` 改 `psycopg[binary,pool]`；`.gitignore` 加 `.uv-cache/`
- [x] 2.6 `scripts/verify.sh`：`PG_DSN` 被代码读取、PG 后端存在、列白名单与建表脚本列集合一致、台账与测试阈值同步
- [x] 2.7 质量门：全量 `pytest`、`bash scripts/verify.sh`、`bash scripts/demo.sh`（十四场景不回归）

---

> **状态**：2026-12-05 完成。证据：`pytest` 467 passed / 3 skipped（无 `PG_DSN` 时集成用例 skip）、
> `scripts/verify.sh` → `verify OK`、`scripts/demo.sh` 十四场景全部符合预期。
>
> 实施期两处细化：① 读路径不复用写池，`iter_rows`/`row_hash_at`/`aggregate_usage` 各开短命连接
> （语句超时 60 秒），否则「写要快、读要能跑完」只能二选一；② 导出不逐行取哈希，改 `export_meta()`
> 一次查询给出条数与首尾行哈希，再由 `stream_rows()` 流式读行（`store.export_meta` 在无 PG 时退化逐行扫）。
