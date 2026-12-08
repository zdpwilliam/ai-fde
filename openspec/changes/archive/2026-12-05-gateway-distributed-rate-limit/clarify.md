# Clarify — gateway-distributed-rate-limit

## Decisions

| 编号 | 决策点 | 结论 | 理由 |
|---|---|---|---|
| D173 | 共享存储 | **Redis** | 已在依赖里、审计队列已接；毫秒级、Lua 原子计数天然适合；PG 每次请求一次写事务，会把推理前的路径拖慢 |
| D174 | 计数算法 | **1 秒分桶计数**（`HINCRBY` 一桶两字段，判定时汇总最近 60 桶） | 内存与请求数无关；退款能精确扣回原桶；固定窗口会在边界被打穿近 2 倍 |
| D175 | 退款定位 | **协议加 `charge_id`**（`admit` 返回凭据号，`refund(charge_id, tokens)`） | 跨进程无法「从队尾往前扣」；凭据号编码键与随机后缀，不需要额外状态 |
| D176 | 存储故障 | **fail-open + 告警**，与现状一致 | 限流是保护层，审计才是不可省的；Redis 抖动不该变成全站 5xx |
| D177 | 启用方式 | **`REDIS_URL` 非空即启用**，空则进程内 | 与 `PG_DSN`、`AUDIT_QUEUE_URL` 一个套路，旧部署零改动 |
| D178 | 键形与清理 | `rl:{endpoint}:{subject}:{sec}` 分桶哈希；`rl:charge:{id}` 凭据；分桶 TTL 61 秒、凭据 TTL 120 秒 | 不需要独立清理任务；过期由 Redis 负责 |
| D179 | 六头口径 | 形状不变，数值改为**全局**剩余 | 多副本下报本进程剩余等于说谎 |
| D180 | 429 契约 | 不变（`rate_limit_exceeded` / `token_quota_exceeded`） | 只换账本，不换对外语义 |
| D181 | 窗口长度 | 仍 60 秒 | 与既有阈值键、`Retry-After` 口径一致 |
| D182 | 测试策略 | 内存假账本测限流器逻辑 + 假客户端测脚本构造；真 Redis 仅在有地址时跑 | 本机无 Redis 服务，不能把 CI 卡在外部依赖上 |
| D183 | change 形态 | 新建 `gateway-distributed-rate-limit`，对 `gateway-rate-limit` 写 ADDED 需求 | 能力边界未变，只换账本介质 |

### 键与凭据的具体形状（D175/D178 的落地细节）

- 分桶键：`rl:{endpoint}:{subject}:{unix_seconds}`，哈希字段 `r`（次数）与 `t`（用量）。
- 用 `{endpoint:subject}` 作为 Redis Cluster 的哈希槽标签，保证同一主体的 60 个桶落在同一槽，Lua 才能一次读全。
- 凭据键：`rl:charge:{charge_id}`，值里存 `bucket` 与 `tokens`；`charge_id = "{key}#{随机 8 位}"`。
- 退补是 `HINCRBY bucket t -tokens` 后删除凭据键：重复退补自然成为空操作。

### 推断项（未追问，若有异议请指出）

1. **不做**「降级到进程内限流」：多副本下每个进程各自计数，实际阈值仍是 N 倍，只会让人误以为还挡着。
2. `peek` 与 `admit` 共用同一段求和逻辑，只是不写入；`peek` 失败返回满额快照（与 fail-open 同向）。
3. 分桶时间取自 Redis 服务端时间以外的本地时钟——多机时钟漂移会让窗口边界略有偏移，可接受（限流不是计费）。
4. `charge_id` 为空时退补按旧行为处理（进程内实现），兼容既有调用点。

## 问题与意图

多副本部署时，限流账本各记各的：配 60 次/分，起 4 个 worker 就等于 240 次/分。这不是配置问题，是记账问题。本 change 只换账本介质，不动阈值、不动对外形状。

## 范围

- **纳入**：`gateway/limit/`（协议、进程内实现、Redis 实现）、`gateway/main.py` 的预扣与退补接线、测试、文档、`.env.example`、`scripts/verify.sh`。
- **排除**：阈值语义、429 形状、六个头的字段集合、审计链路、路由。

## 落位

- 协议与两个实现：`gateway/limit/limiter.py`（进程内）与新增 `gateway/limit/redis_limiter.py`（共享）。
- 装配：`gateway/main.py::build_server` 按 `REDIS_URL` 选实现，构造失败只告警。
- 退补：`_refund_safe` 改为凭据号入参；`_settled_quota` 不变（仍 `peek`）。

## 接口细节

- `LimitDecision` 增 `charge_id: str = ""`。
- `RateLimiter.refund(charge_id: str, tokens: int)`——由 `refund(key, tokens)` 变更而来，两处调用点同步。
- `SlidingWindowLimiter` 的 `charge_id` 形如 `"{key}#{uuid}"`，`refund` 从 `#` 处拆回键，沿用「从队尾往前扣」的近似语义（单进程内误差为零）。
- Redis 实现：`RedisBucketLimiter(store)`；`store` 是协议 `BucketStore`（`admit` / `peek` / `refund`），真实实现 `RedisBucketStore(client)` 用 Lua，测试用 `FakeBucketStore`。

## 质量门

- `pytest tests/test_limit.py tests/test_limit_redis.py tests/test_rate_limit.py` 全绿。
- `scripts/verify.sh`：`REDIS_URL` 被代码读取、Redis 限流实现存在、`charge_id` 出现在协议与两处退补、台账与测试阈值同步。
- 全量 `pytest`、`scripts/demo.sh` 十四场景不回归。

## 关联场景清点

| 消费点 | 文件 | 是否受影响 | 说明 |
|---|---|---|---|
| 额度协议 | `gateway/limit/limiter.py` | 是 | 加 `charge_id`、改 `refund` 签名 |
| 进程内账本 | `gateway/limit/limiter.py` | 是 | 生成凭据号、按凭据拆键退补 |
| 共享账本 | `gateway/limit/redis_limiter.py` | 新增 | Lua 原子判定 + 凭据退补 |
| 判定包装 | `gateway/limit/__init__.py` | 否 | `enforce` 透传返回值即可 |
| 端点预扣 | `gateway/main.py::_throttle` | 是 | 透传 `charge_id` |
| 两形态退补 | `gateway/main.py::_refund_safe`（非流式/流式/502/中断） | 是 | 改凭据号入参 |
| 六头 | `gateway/contract.py::headers` | 否 | 形状不变，值来自 `peek` |
| 限流测试 | `tests/test_limit.py`、`tests/test_rate_limit.py` | 是 | 退补调用点改签名 |
| 审计/导出/路由 | `gateway/audit/*`、`gateway/router/*` | 否 | 不读限流账本 |

## 字段归属结论

本 change **不新增任何对外字段**，只改六个既有头的取值口径（本进程 → 全局）。`charge_id` 是进程内凭据，**不进**响应、不进台账。

## Architecture Direction

用户逐项选定了 D173–D177（全部推荐项），并以「确认，按这份摘要写六件套」确认方案摘要；随后指示「按顺序做，先做第 1 项」。方向为：只换介质，不换语义。

## Authoring Tier

标准档：完整 clarify / proposal / spec / design / tasks，无原型界面。

## 执行边界

```yaml
task_groups:
  - id: G1
    title: 凭据号与共享账本
    allowed_directories: [gateway/limit/, tests/]
    allowed_packages: [gateway.limit]
  - id: G2
    title: 装配、接线、文档与验收
    allowed_directories: [gateway/, tests/, scripts/, docs/]
    allowed_packages: [gateway]
```

## Initial Capabilities

- `gateway-rate-limit`（既有）：新增「跨副本共享账本」需求。