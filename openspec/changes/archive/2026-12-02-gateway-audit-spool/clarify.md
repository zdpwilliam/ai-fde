## Decisions（决策结论）

> 任务来源：`docs/README.md` 已知缺口 5 ——「审计库是单点：fail-closed 保证了不留痕，但没解决『审计库挂了就不能服务』」。
> 用户指令（m01032）：「继续按规划执行下一个任务，不要停」。
> 访谈分两批共 10 问（D52–D61），全部由用户在选项间选定；结论列即最终口径。

| 编号 | 决策点 | 结论 | 未采纳的选项与原因 |
|---|---|---|---|
| D52 | 放行条件 | 两级写入链：主库 → spool；两级都失败才 503 | 只记 spool 不做放行依据：缺口只完成一半，服务照样挂；先重试再落盘：故障时每个请求多等一次超时 |
| D53 | spool 介质 | 本地 JSONL 按天滚动 + 写完 `fsync` | SQLite：多一个要维护的本地库，故障面与主库重复；纯内存队列：进程一挂全丢，「落盘才放行」成空话 |
| D54 | 重放触发 | 启动一次 + 后台定时 + 手动 CLI | 只在启动：主库恢复要重启服务，进行中的对话全丢；只给 CLI：恢复了没人跑，等于把单点从库挪到了人 |
| D55 | 链位置 | 重放时插到当前链尾，`prev_hash` 与 `row_hash` 在重放那一刻现算 | spool 自成子链：要额外接驳点记录与验链分支，复杂度明显上升；先写半行：破坏「只追加且每行自证」 |
| D56 | 审计号 | 只进 spool 时 `X-Gateway-Audit-Id` 返回 `0`，不新增响应头 | 加 `X-Gateway-Audit-Pending`：改契约快照与 spec；返回 spool 序号：主库里查不到，客户端拿去查得 404 |
| D57 | 验链 | `/v1/audit/verify` 响应新增 `pending`（待重放行数） | 不动验链：「链完整」会掩盖一段没入库的历史；`pending>0` 判 `ok=false`：把确定结论变成不确定 |
| D58 | 容量 | 总字节封顶（默认 64MB），超限即 503 + 告警 | 不封顶：磁盘满时服务直接崩，比 503 更难收拾；阻塞等待腾空：慢客户端会把请求线程拖死在内核写里 |
| D59 | 死信 | 单行重试达上限（默认 5 次）后移入 `.dead/` 并告警，后续行继续补 | 无限重试：一行坏数据堵死整条 spool，验链永远有 pending；直接丢弃：审计行静默消失，合规上最不能接受 |
| D60 | 并发 | 重放前取 spool 目录排他锁（原子创建 + 陈旧锁超时视为失效），拿不到就跳过本轮 | 声明单进程前提：多 worker 时同一 `prev_hash` 插两行，链必断；库级锁：需先有 PG backend |
| D61 | 运维入口 | `scripts/audit_replay.py`：`--status` 看 pending、`--replay` 补账、`--limit` 限额 | 只有服务内定时器：紧急时无法就地补账；做成管理端点：多一条路由 + 一套鉴权契约 |

### 说明：D62 不单独成问

上一轮访谈编号到 D51，本次从 D52 起连续。**D62（spool 段与库内新行交错）是 D55 的推论**：
既然 spool 行一律插到「重放那一刻的链尾」，它必然排在库内所有既有行之后，交错问题在语
义上不存在，不需要额外机制。这一条记在此处，避免后人以为漏了一个决策。

### 问题与意图

审计是这条网关的合规底线：`fail-closed` 保证「没留痕就不发字节」。但它把审计库变成了可用性
单点——库一挂，整条服务随之停摆。缺口 5 要求的是**在保住「必须落在某个持久介质上」的前提下，
不再要求那一个介质必须此刻可用**。

### 范围与边界

- 纳入：`gateway/audit/`（写入链、spool、重放、死信、锁）、验链端点响应新增 `pending`、
  `scripts/audit_replay.py`、`docs/` 三份与 `.env.example`。
- 排除：PG backend 实现（另立 change；本 change 的 spool 通过协议注入，与具体 backend 解耦）、
  保留期删除与重建锚点（SOP 已有）、审计内容字段本身（不改行结构）。

### 落位

- `gateway/audit/spool.py`：新文件，JSONL 读写、容量判定、死信转移、排他锁。
- `gateway/audit/store.py`：`AuditLog.append` 增加第二级写入；`ChainReport` 增加 `pending`。
- `gateway/main.py`：仅在 `verify_audit` 的响应里多带 `pending`，并装配 spool 与重放器。
- `scripts/audit_replay.py`：新脚本，与 `scripts/check_spec.py` 同层级。

### 接口细节

- spool 目录与上限从环境读：`AUDIT_SPOOL_DIR`（默认 `./.spool`）、`AUDIT_SPOOL_MAX_BYTES`
  （默认 67108864）、`AUDIT_SPOOL_MAX_ATTEMPTS`（默认 5）、`AUDIT_SPOOL_REPLAY_SECONDS`（默认 60，0 关闭定时重放）。
- 响应头与错误体**不变**：`X-Gateway-Audit-Id` 仍是十进制整数，只进 spool 时为 `0`。

### 质量门

- `pytest` 全绿（现基线 318，本 change 后应上升）；`bash scripts/verify.sh` 九段全过；
  `python scripts/check_spec.py` 通过；`--check` 快照无漂移（`pending` 属 audit 端点，不动 chat 快照）。

### 关联面

- `docs/README.md` 缺口 5：本 change 完成后销账并改写成「已实现，剩 PG backend 未做」。
- `docs/02-compliance-lab.md`：补一节「审计库不可用时的服务行为」，说明 503 与放行的分界。
- `docs/00-decisions.md`：新增 E12 与变更记录行。
- `deploy/pg/init/01-audit.sql`：**不动**——spool 不改表结构。
- `tests/test_gateway.py` 的 `FailingAuditBackend` 与既有 503 断言：语义从「主库失败即 503」
  变为「主库与 spool 都失败才 503」，既有用例需要补一个「spool 也不可用」的前置。

## Users & Scenarios（用户与场景）

1. **平台运维**：凌晨 PG 重启，网关仍返回 200；恢复后 spool 在 60 秒内自动补完，验链 `ok=true` 且 `pending=0`。
2. **合规审计员**：主库不可用期间来查审计，看到 `pending=7`，知道「链完整，但这段时间有 7 行还在本地待补」。
3. **租户**：全程无感知，不因平台侧数据库故障而收到 503。

## Related-Surface Survey（关联场景清点）

| 消费入口 | 位置 | 本 change 的影响 |
|---|---|---|
| 非流式写审计 | `gateway/main.py::_chat_once` → `_audit_or_503` | 主库失败不再直接 503，改由 spool 兜底 |
| 流式开流审计 | `gateway/main.py::_stream_chat` | 同上；开流那一行仍是「先落定再发字节」 |
| 流式收流审计 | `gateway/main.py::_close_stream_audit` | 失败仍只记日志（字节已发），但 spool 会让它大概率成功 |
| 429 台账 | `gateway/main.py::_record_throttle` | 走同一条 `append`，自动获得 spool 兜底 |
| 验链接口 | `gateway/main.py::verify_audit` | 响应新增 `pending` 字段 |
| 读审计列表 | `gateway/main.py::read_audit` | 不变（只读库内行，不含 spool 中尚未补录的） |
| 端到端演示 | `tools/demo_flow.py` 场景 8 | 打印 `pending`，断言其为 0 |

## 字段归属结论（Field Placement）

| 字段 | 归属 | 形态 |
|---|---|---|
| `pending` | 仅 `GET /v1/audit/verify` 响应体 | 整数（≥0） |
| `X-Gateway-Audit-Id` | 全部响应头（语义不变） | 十进制整数；只进 spool 时为 `0` |
| spool 路径与容量 | 仅服务端配置 | 环境变量，不出现在任何响应中 |
| 重放结果 | 仅 CLI 输出与日志 | 人读文本 |

## Architecture Direction

用户在两批访谈中逐条选定 D52–D61，方向可概括为：**把「必须留痕」从「必须写进主库」放宽为
「必须落在某个持久介质」，并让补录成为后台可恢复的动作**。用户原文（m01032）：
「继续按规划执行下一个任务，不要停」——即接受按此方向直接进入提案，不再单独确认方向。

## Authoring Tier

标准档：五件套齐备（clarify / proposal / spec / design / tasks）+ 无界面声明。

## 执行边界

```yaml
task_groups:
  - id: G1
    title: 写入链与 spool 组件
    directories: [gateway/audit/, tests/]
  - id: G2
    title: 端点装配、验链字段与运维脚本
    directories: [gateway/, scripts/, tests/, docs/, tools/, .env.example]
```

## Initial Capabilities

- `gateway-audit-durability`（新）：两级写入、spool 生命周期、重放与死信。
- `gateway-audit-api`（改）：验链响应新增 `pending`。
