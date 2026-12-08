# Tasks — gateway-audit-spool

> 任务按「实现 + 测试 + 质量门」成组；测试随实现同组，不单开验证组。
> 来源：`clarify.md` 的 D52–D63 与 `design.md` 的六条决策。
>
> **状态：2026-12-02 全部完成。** 证据 —— `pytest` 333 passed（8.5s）、`bash scripts/verify.sh`
> 十段全过（含新增的「降级留痕形状」）、`bash scripts/demo.sh` 十场景实跑通过
> （场景 10 打印审计号 `[0, 0, 0]` → 补录 3 条 → `ok=True checked=3`、顺序保真）。
> 实施期两处细化：① 待补目录只能建在仓内（系统 Temp 与点开头目录在沙箱内 `WinError 5`），
> 故演示脚本用 `runs/spool-demo-<pid>` 并在结束时清理；② `AuditLog` 与 `InMemoryAuditBackend`
> 的 `rows()` 不返回待补行，`pending()` 只能来自 spool 自身计数。

## 组 1 — 待补记录与两级写入

- [x] 1.1 新建 `gateway/audit/spool.py`：待补记录的数据结构、按天滚动的 JSONL 追加写（写入后 flush + fsync）、总字节封顶、单行尝试计数、死信转移、文件排他锁（原子创建 + 陈旧接管）、`replay()` 逐条插到当前链尾并现算链值、`pending()` 计数（不产生副作用） [spec:gateway-audit-durability#待补记录的落盘格式与容量] [spec:gateway-audit-durability#补录与接链顺序]
- [x] 1.2 改造 `gateway/audit/store.py`：`AuditLog.append` 变成两级——主库成功照旧返回行号；主库失败则落待补并返回 `0`；两级都失败抛 `AuditUnavailable`；新增 `pending()` 与 `replay()` 转发；`full_text` 参数保持既有语义 [spec:gateway-audit-durability#两级写入与放行语义]
- [x] 1.3 新建 `tests/test_audit_spool.py`：用 `tmp_path` 覆盖落盘格式、容量封顶、按序补录后链连续、补录时刻决定链位而非发生时刻、补录中断保留待补、坏行转死信不堵路、并发补录只一方生效、陈旧锁接管、主库正常时不碰 spool [spec:gateway-audit-durability#死信与单行重试上限] [spec:gateway-audit-durability#同一时刻一个补录者]
- [x] 1.4 质量门：`python -m compileall gateway/audit` 通过；`pytest tests/test_audit_spool.py tests/test_audit.py -q` 全绿（既有链完整性测试不得回归）

## 组 2 — 端点装配、验链口径与运维入口

- [x] 2.1 改造 `gateway/main.py`：`build_server` 装配 spool（读四个环境变量、启动时建目录）、后台定时重放任务、`verify_audit` 返回体加 `pending` [spec:gateway-audit-api#验链结论形状冻结]
- [x] 2.2 改 `tests/test_gateway.py`：既有「审计不可用返回 503」用例改为「主库失败但 spool 可写 → 200 且审计号为 0」与「两级都失败 → 503」两条；验链用例补 `pending == 0` [spec:gateway-audit-durability#两级写入与放行语义]
- [x] 2.3 改 `tests/test_gateway_stream.py`：开流审计 503 用例同样拆成「降级放行」与「两级皆失败」两条，并断言降级时流照常下发、响应头审计号为 `0` [spec:gateway-audit-durability#两级写入与放行语义]
- [x] 2.4 新建 `scripts/audit_replay.py`：`--status` / `--replay --limit N`，输出待补条数、目录、最早一条时间与本次补录结果 [spec:gateway-audit-durability#补录与接链顺序]
- [x] 2.5 改 `tools/demo_flow.py`：新增「主库宕机」场景（注入失败 backend），演示「请求仍 200、审计号为 0、pending 上涨、恢复后补录、验链 ok 且 pending 归零」五步 [spec:gateway-audit-durability#补录与接链顺序]
- [x] 2.6 改三份文档：`docs/00-decisions.md` 新增 `E12` 与变更记录；`docs/README.md` 缺口 5 销账并改写为「待补行不在 `GET /v1/audit` 里」等新缺口；`docs/02-compliance-lab.md` 补「降级留痕时客户端、审计员各看什么」 [spec:gateway-audit-durability#两级写入与放行语义]
- [x] 2.7 改 `.env.example`（四个 `AUDIT_SPOOL_*` 键 + 注释）与 `scripts/verify.sh`（四键存在性、`pending` 形状校验、测试数阈值上调） [spec:gateway-audit-api#验链结论形状冻结]
- [x] 2.8 质量门：全量 `pytest`；`bash scripts/verify.sh`；`bash scripts/demo.sh` 十场景（含新增的第 10 个降级场景）
