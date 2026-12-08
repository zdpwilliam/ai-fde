# tasks — 审计外部化队列

> 状态：**已完成（2026-12-02）**。决策见 `clarify.md`（D101–D122）。
>
> 验证证据：`pytest` 405 项通过（9.09s）；`bash scripts/verify.sh` 十段全 OK；
> `bash scripts/demo.sh` 十二场景全过（场景 12 实测「审计号 [0,0,0] → 补链 3 条 → ok=True checked=3」）。
>
> 实施期细化（与提案的差异，均为收紧）：
> 1. `AuditLog._degrade` 捕获**任意异常**而非只 `QueueUnavailable`——否则队列客户端自身有 bug 时
>    请求会变成 500，那就从「审计写不进去」变成了「审计代码写错了」。
> 2. `AuditSpool.write_dead` 改为独立实现：队列消息没有 `seq`，文件名要自造唯一后缀，
>    否则同一天的多条死信会挤进一个文件，按条排查时分不清。
> 3. `build_server` 构造队列失败只记 warning 并退回两级，**不让服务起不来**。
> 4. worker 入链走 `AuditLog.commit_queued`：先按 `request_id` 查一次（幂等），
>    backend 没有该能力时退回主库唯一索引兜住重投。

## 组 1 · 队列实现与三级降级（契约与库）

- [x] 1.1 新增 `gateway/audit/queue.py`：`AuditQueue` 协议（`publish` / `claim` / `ack` / `pending`）、`QueueUnavailable`、`RedisStreamQueue`（`XADD MAXLEN ~`、单消费者组 `XREADGROUP`、`XACK`、投递超时默认 200ms）`[spec:gateway-audit-queue#投递载荷与本地待补同口径]`
- [x] 1.2 `gateway/audit/store.py`：`_degrade` 插入队列一级（主库 → 队列 → 本地文件），未配队列时保持两级；`pending()` 改为合并计数 `[spec:gateway-audit-queue#台账写入的三级降级]`
- [x] 1.3 `deploy/pg/init/01-audit.sql`：`audit_log` 加 `UNIQUE (request_id)` 索引与迁移注释 `[spec:gateway-audit-queue#至少一次投递与入链幂等]`
- [x] 1.4 新增 `tests/test_audit_queue.py`：假队列实现（`FakeQueue`）驱动的三级降级四例、载荷口径两例、队列满回退、未配队列两级行为 `[spec:gateway-audit-queue#台账写入的三级降级]`
- [x] 1.5 质量门：`pytest tests/test_audit_queue.py` 全绿；`compileall gateway` 通过

## 组 2 · worker、装配、部署与文档

- [x] 2.1 新增 `scripts/audit_worker.py`：`--once` / `--interval` / `--limit`；循环四步（读 → 去重 → 入链 → 确认）；失败计次达上限转 `.dead/` 并确认；周期性日志 `[spec:gateway-audit-queue#单消费者保序与死信]`
- [x] 2.2 `gateway/main.py`：`build_server` 按四个键构造队列并注入；`verify_audit` 的 `pending` 走合并计数 `[spec:gateway-audit-queue#积压口径合并上报]`
- [x] 2.3 `tests/test_audit_queue.py` 补 worker 相关：单消费者保序（A→B→C 链连续）、坏消息转死信后后续消息仍可入链、重投不产生重复行 `[spec:gateway-audit-queue#单消费者保序与死信]`
- [x] 2.4 worker 每轮先消费队列、再从本地文件取至多配额条数（默认 50，`AUDIT_QUEUE_FILE_QUOTA` 可覆盖）；周期清理超过 7 天的死信并把被删清单打进日志 `[spec:gateway-audit-queue#补链顺序与死信保留]`
- [x] 2.5 `tests/test_gateway.py` / `tests/test_gateway_stream.py`：`pending` 合并断言；不配队列时既有用例不回归 `[spec:gateway-audit-queue#积压口径合并上报]`
- [x] 2.6 新增 `scripts/demo_audit_queue.py`（离线，用假队列）：主库挂 → 投队列 → worker 补链 → 验链通过；`tools/demo_flow.py` 场景 12 调用它 `[spec:gateway-audit-queue#单消费者保序与死信]`
- [x] 2.7 `deploy/docker-compose.yml`：`redis:7-alpine` + `--appendonly yes` + 卷 + healthcheck；`.env.example` 加四个 `AUDIT_QUEUE_*` 键；`requirements.txt` 加 `redis>=5.0` `[spec:gateway-audit-queue#台账写入的三级降级]`
- [x] 2.8 三份 docs：`docs/00-decisions.md` 新增 E16 + 变更记录；`docs/README.md` 两条缺口（AOF 丢最后 1 秒、单消费者吞吐上限）；`docs/02-compliance-lab.md` 新增「待补记录的三级容器」一节（含 Redis 属敏感数据边界）`[spec:gateway-audit-queue#积压口径合并上报]`
- [x] 2.9 `scripts/verify.sh`：四键存在、worker 脚本存在、`pending` 合并路径检查、阈值同步 `[spec:gateway-audit-queue#积压口径合并上报]`
- [x] 2.10 质量门：全量 `pytest`、`bash scripts/verify.sh`、`bash scripts/demo.sh`（十二场景）
