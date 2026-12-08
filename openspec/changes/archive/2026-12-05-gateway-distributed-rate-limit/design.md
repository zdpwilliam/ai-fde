# Design — gateway-distributed-rate-limit

## Context

限流账本是进程内 `deque`：每个副本各记一本，多副本时实际阈值被放大 N 倍，六头里的剩余额度也只是本进程的。
阈值键、判定时序、429 形状、审计留痕都已冻结，本 change 只换介质。

## Goals / Non-Goals

- 目标：共享计数、原子判定、凭据退补、未配置零改动、故障 fail-open。
- 非目标：不改阈值语义、不改对外形状、不做「跨副本的精确毫秒窗口」、不做独立的全局配额服务。

## Decisions

1. **Redis + Lua，而非 PG**。限流在推理前的热路径上，PG 每请求一次写事务会把 RT 拖长；
   Redis 的分桶 `HINCRBY` 与求和可以是同一个脚本，天然原子。审计已接 Redis，部署上没有新增组件。
2. **1 秒分桶**。内存上界 = 主体数 × 端点数 × 60，与 QPS 无关；固定窗口会在边界被打穿近 2 倍，
   ZSET 逐请求一条会在热点主体上把内存顶起来。
3. **凭据号编码「键 + 随机后缀」**。`refund(charge_id, tokens)` 不需要服务端保存「谁扣了哪一格」的映射；
   Redis 侧另存一个凭据键（`bucket` + `tokens`），退完即删，重复退补自然空操作。
4. **判定按「先算后写」且在一次脚本里**。脚本内先求和最近 60 桶（含当前秒），超了直接返回拒绝、不写；
   没超才 `HINCRBY` 当前桶并写凭据。这样两个副本并发时不会各自看到「还差一点」而双双通过。
5. **键用哈希槽标签**。`rl:{endpoint:subject}:{sec}` —— 大括号部分才是槽标签，同一主体的 60 个桶同槽，
   Cluster 下脚本才能一次读全；单机模式下无副作用。
6. **失败语义沿用 fail-open**。账本异常在 `enforce` 的兜底里被吞掉并告警；`peek` 失败返回满额快照。
   理由：限流是保护层，审计才是「写不进去就别服务」的那层。

## Data Model

| 键 | 类型 | 内容 | TTL |
|---|---|---|---|
| `rl:{endpoint:subject}:{sec}` | Hash | `r` 次数、`t` 用量 | 61 秒 |
| `rl:charge:{charge_id}` | Hash | `bucket`（分桶键）、`tokens` | 120 秒 |

- `charge_id = "{key}#{uuid4().hex[:8]}"`；进程内实现从 `#` 处拆回键。
- 求和范围：`[now - 59, now]` 共 60 个桶；`Retry-After` 取「最早仍有事件的桶」出窗秒数。
- 不建索引、不做后台清理：TTL 即清理。

## Rule Boundary Attachment

| 规则 | 挂载点 | 说明 |
|---|---|---|
| 共享计数与判定 | `RedisBucketStore.admit`（Lua） | 求和与写入同一原子动作 |
| 凭据退补 | `RedisBucketStore.refund`（Lua） | 读凭据 → 回扣原桶 → 删凭据 |
| 未配置退回 | `build_server` 选实现 | `REDIS_URL` 为空即进程内 |
| 故障放行 | `gateway/limit/__init__.py::enforce` | 既有兜底，不改 |

## Interface & Implementation Mapping

- `LimitDecision.charge_id`：判定通过时非空；拒绝时为空（拒绝不记账，也无需退补）。
- `RateLimiter.refund(charge_id, tokens)`：四个调用点（非流式成功/失败、流式成功/中断）。
- `RedisBucketLimiter(store)`：`store` 为 `BucketStore` 协议，便于用纯 Python 假实现测逻辑。
- `RedisBucketStore(client)`：两个脚本（判定、退补），脚本体写在模块常量里，便于测试断言参数形状。

## Risks

| 风险 | 影响 | 缓解 |
|---|---|---|
| 多机时钟漂移 | 窗口边界偏移数十毫秒 | 限流不是计费，接受；文档写明 |
| Redis 成为新单点 | 抖动时限流失效 | fail-open + 告警；不配即不启用 |
| 脚本写错导致误放行 | 阈值形同虚设 | 假账本单测覆盖判定顺序；真 Redis 用例可选跑 |
| Cluster 跨槽 | 脚本被拒 | 键带 `{endpoint:subject}` 槽标签 |
| 凭据泄漏（未退补） | 内存缓慢增长 | 凭据 TTL 120 秒兜底 |

## Migration Plan

- 新增 `REDIS_URL`（`.env.example` 注释写明「不填即单进程」）。
- 回滚：清空 `REDIS_URL` 重启即可，无需数据迁移；共享账本里的键会自行过期。

## Open Questions

- 是否需要在 `/v1/audit` 之类的地方暴露「账本后端是哪种」？（暂不做：部署自证，不进契约。）