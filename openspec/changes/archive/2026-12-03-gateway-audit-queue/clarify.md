# clarify — 审计外部化队列（gateway-audit-queue）

## Decisions（决策结论）

| 编号 | 决策 | 选择 | 为什么 | 落位 |
|---|---|---|---|---|
| D101 | 队列介质 | **Redis Stream** | 本地文件是单机天花板，PG 整体故障时也无法投递；Redis 是独立通道，PG 挂了仍能接账 | `gateway/audit/queue.py` |
| D102 | 消费位置 | **独立进程 `scripts/audit_worker.py`** | 补链与业务解耦：网关重启不影响补录，补录不占网关事件循环 | `scripts/audit_worker.py` |
| D103 | 三级顺序 | **串行降级：主库 → Redis → 本地 spool** | 顺序串行、每次只走一条路，语义最好解释；代价是 Redis 超时进请求路径（靠短超时控制） | `gateway/audit/store.py` |
| D104 | 投递语义 | **至少一次 + 入链幂等** | 恰好一次需要分布式事务；至少一次 + 幂等键是唯一诚实的实现 | `store.py` / `worker` |
| D105 | 幂等键 | **`request_id` 唯一约束** | 幂等不依赖消费者状态；重投在主库层面被唯一索引挡掉 | `deploy/pg/init/01-audit.sql` + `store.py` |
| D106 | 顺序保证 | **单消费者保序** | 链的 `prev_hash` 全局串行；多消费者最终也要串起来，不如不假装并发 | `scripts/audit_worker.py` |
| D107 | 队列不可用 | **退回本地 spool（两级变三级）** | 可用性最好；只要有一级落定就算留痕 | `store.py::_degrade` |
| D108 | 背压 | **`MAXLEN ~` 近似上限 + 满则退回 spool** | 不把「积压」升级成「停止服务」；近似裁剪丢掉的最旧消息通常已在文件里有备份 | `gateway/audit/queue.py` |
| D109 | 积压可见性 | **复用 `/v1/audit/verify` 的 `pending`** | 契约零膨胀；看不出卡在哪一级是它的代价 | `gateway/main.py` |
| D111 | 配置键 | **四个独立键** | 每键一义；不配 URL 就自然退回两级 | `.env.example` / `build_server` |
| D112 | 观测 | **worker 日志 + `pending`** | 与现有风格一致（全仓无 `/metrics`） | `scripts/audit_worker.py` |
| D114 | 载荷口径 | **与 spool 同口径的整行** | 一条消息 = 一行台账，补链不用再拼接；代价是 Redis 里也有正文 | `gateway/audit/queue.py` |
| D115 | 死信归属 | **沿用本地 `.dead/` 目录** | 与 spool 同一套约定、同一目录；不另开通道 | `scripts/audit_worker.py` |
| D118 | 客户端与测试 | **`redis.asyncio` + 协议注入 + 可选集成测试** | 日常测试不连服务；真 Redis 语义由标记为 `redis` 的集成测试守 | `tests/` |
| D119 | 部署与持久化 | **compose 起 `redis:7-alpine` + AOF + 卷 + healthcheck** | Redis 是主张量级渠道，重启不能丢未消费消息 | `deploy/docker-compose.yml` |

| D120 | Redis 部署位置 | **与 PG 不同机** | 同机部署时一次主机故障会同时带走台账与队列，等于没做外部化 | `deploy/docker-compose.yml` + 部署文档 |
| D121 | 补链顺序 | **先队列后文件**，且每轮给文件侧固定配额 | 队列里是新账（可能还有 MAXLEN 裁剪风险，积压越久越可能被裁），先补它；文件里的老账 `ts` 保真，晚补不影响正确性，但不能无限推迟——配额防饥饿 | `scripts/audit_worker.py` |
| D122 | 死信保留 | **保留 7 天，之后自动清理** | 死信是给人排查的，不是长期存档；无限增长会把磁盘吃满，而它本该是最后一道的旁证 | `scripts/audit_worker.py` |

### 推断项（未追问，理由写在此处）

- **D110 `pending` 语义**：D109 选了「复用 pending」，故 `pending` = 本地文件待补 + 队列待补的**合并计数**，不拆两个字段。
- **D113 测试策略**：由 D118 决定——假队列实现同一协议，另留真 Redis 集成测试。
- **D116 投递时延承诺**：不对外承诺。队列的投递时延取决于 worker 轮询间隔，承诺了就要写进契约并测，收益不抵成本。
- **D117 横向扩展**：本轮不做。单消费者是吞吐上限，也是保序的前提；要多消费者得先解决链的串行化。

> 三条 Open Question（部署位置、补链顺序、死信保留）已由用户于 2026-12-02 定案，见 D120–D122。

## 问题意图

现在是「主库写不进 → 落本地文件 → 定时扫文件补链」。这条路径能自证不丢，但天花板写死在单机：文件在网关那台机器的磁盘上，网关进程崩了、磁盘写满、机器下线，账就停在原地。改成队列后，账离开网关进程，**补录不再依赖那台机器的存活**。

## 范围

**纳入**：`gateway/audit/queue.py`（新）、`gateway/audit/store.py`（降级路径）、`gateway/main.py`（装配与 `pending`）、`scripts/audit_worker.py`（新）、`scripts/demo_audit_queue.py`（新，离线演示）、`deploy/docker-compose.yml`、`deploy/pg/init/01-audit.sql`（唯一索引）、`.env.example`、`requirements.txt`、`scripts/verify.sh`、三份 docs。

**不做**：`gateway/audit/spool.py` 不改（它已是最后一道，改它等于动底线）；`scripts/audit_replay.py` 保留为「没有 Redis 时的补录入口」，语义不变；不加指标端点；不做多消费者。

## 落位

- 投递：`AuditLog._degrade()` 内，主库失败之后、写 spool 之前。
- 消费：独立进程，复用 `AuditLog._commit_spooled()` 的入链逻辑（同一套哈希计算）。
- 幂等：主库 `request_id` 唯一索引；worker 入链前查一次。
- 观测：`verify_audit` 的 `pending` 改为合并计数。

## 接口细节

- `AuditQueue` 协议：`async publish(record) -> str`（返回消息 id）、`async claim(count) -> List[Entry]`、`async ack(entry)`。
- `RedisStreamQueue(url, stream, maxlen, timeout_ms)`：`XADD MAXLEN ~ N`、`XREADGROUP`（单消费者组）、`XACK`。
- 失败语义：`QueueUnavailable` 只由投递抛出（调用方据此退回 spool）；消费侧失败计次。
- worker 参数：`--once`（补一轮就退，给测试与 cron）、`--interval N`、`--limit N`。

## 质量门

`pytest` 全绿（当前 384 项）；`bash scripts/verify.sh` 十段 OK；`bash scripts/demo.sh` 十一场景不回归；新增离线演示脚本可独立跑通；Redis 相关测试在无服务时 skip 而非失败。

## Related-Surface Survey（关联场景清点）

| 位置 | 关系 | 处置 |
|---|---|---|
| `gateway/audit/store.py::_degrade` | 降级路径 | 改：插入队列一级 |
| `gateway/main.py::build_server` | 装配 | 改：按四个键构造队列并注入 |
| `gateway/main.py::verify_audit` | `pending` 口径 | 改：合并计数 |
| `gateway/audit/spool.py` | 最后一道 | 不动 |
| `scripts/audit_replay.py` | 无 Redis 时的补录 | 不动 |
| `deploy/pg/init/01-audit.sql` | 幂等索引 | 改：加唯一索引 |
| `deploy/docker-compose.yml` | 部署 | 改：加 redis 服务 |
| `scripts/demo.sh` | 演示编排 | 不动 |
| `docs/00-decisions.md` | 台账 | 改：E16 |
| `docs/README.md` | 缺口清单 | 改：新增两条 |
| `docs/02-compliance-lab.md` | 合规材料 | 改：新增队列一节 |

## Users & Scenarios（用户与场景）

- **租户**：不感知队列。台账写不进主库时仍拿到 200，响应头审计号为 `0`。
- **审计员**：看 `pending` 判断「账到齐没」，但不关心卡在哪一级。
- **平台值班**：看 worker 日志判断队列是否在消费、死信是否在增长。

## 字段归属结论

| 字段 | 归属 | 理由 |
|---|---|---|
| `pending` | `/v1/audit/verify` 响应体 | 已有字段，语义扩大为合并计数；不新增字段 |
| 消息 `id` | Redis 内部 | 不对外暴露，worker 用它确认 |
| `request_id` | 台账行 + 唯一索引 | 幂等键；已在台账里，无新增字段 |

**无新增对外字段。** 这是本 change 的契约目标：换掉内部介质，不改对外形状。

## Architecture Direction

用户于 2026-12-02 确认：「接着开『审计外部化队列』」，并在三轮访谈中确定 15 条决策（D101–D119）。摘要确认原话：「确认这份摘要」。

关键取向：**信任边界后移**——网关只负责「账被至少一个地方接住」，补链是独立进程的职责；Redis 进入敏感数据边界（AOF 里有明文正文）。

## Authoring Tier

`standard`（默认档）：六件套齐全，spec 覆盖行为面，不含原型界面。

## 执行边界

```yaml
task_groups:
  - id: G1
    name: 队列与三级降级
    allowed_paths: [gateway/audit/, tests/, requirements.txt]
  - id: G2
    name: worker、部署与文档
    allowed_paths: [scripts/, deploy/, gateway/main.py, tests/, docs/, .env.example, requirements.txt]
```

## Initial Capabilities

- `gateway-audit-queue`（新增）：三级降级、投递口径、幂等、保序、容量与回退、pending 合并。
- `gateway-audit-api`（修改）：`pending` 的定义扩大为合并计数。
