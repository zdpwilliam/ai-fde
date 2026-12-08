# Proposal — gateway-distributed-rate-limit

## Why

限流账本今天存在每个进程的内存里。配「60 次/分」起 3 个副本，实际容量就是 180 次/分；
`X-RateLimit-Remaining` 也只是本进程的剩余，客户端拿到的数字与真实额度对不上。
这不是阈值配错，是记账记错了地方。

## What Changes

1. 额度协议增加「凭据号」：判定通过时返回一个凭据，退补凭它定位，不再靠「从队尾往前扣」。
2. 新增共享账本实现：按一秒一格计数，判定时汇总最近 60 格，加格与判断在同一个原子动作里完成。
3. `REDIS_URL` 非空即启用共享账本；为空仍是进程内实现，旧部署零改动。
4. 退补改为凭据号入参：成功、失败、客户端断开、审计收尾四条路径统一。
5. 六个额度头数值改为全局剩余；头名、字段集合、429 形状、十个阈值键全部不动。
6. 分桶与凭据都带过期时间，不再需要独立的清理任务。
7. 共享账本连不上时放行并告警，与既有 fail-open 一致。
8. 新增 `tests/test_limit_redis.py`；`tests/test_limit.py` 与 `tests/test_rate_limit.py` 随签名变化调整。
9. 文档补「账本从进程内换成共享之后，哪些话不能再说了」。

## Related Surface

| 面 | 影响 |
|---|---|
| `gateway/limit/limiter.py` | 协议与进程内实现改签名、生成凭据 |
| `gateway/limit/redis_limiter.py` | 新增 |
| `gateway/main.py` | 五端点预扣、两形态四条退补路径 |
| `gateway/contract.py` | 不变（六头形状） |
| `gateway/audit/*`、`gateway/router/*`、`gateway/filter/*` | 不读账本，不受影响 |
| `tests/test_limit.py` / `test_rate_limit.py` | 退补调用点 |
| 文档 / `.env.example` / `verify.sh` | 口径与键 |

## 契约变更点

| 端点 | 变更 | 字段 |
|---|---|---|
| 全部五个端点 | 无形状变化 | 六个 `X-RateLimit-*` / `X-Token-Quota-*` 头数值改为全局口径 |
| `POST /v1/chat/completions` | 无 | 429 形状、短码不变 |

进程内协议 `RateLimiter.refund(key, tokens)` → `refund(charge_id, tokens)` 属内部契约，不出网关。

## Implementation Outline

先定凭据号长什么样 → 让额度协议认识凭据号 → 用「一秒一格」的结构实现共享账本 →
把「加一笔」与「算是否超」放进同一个原子动作 → 退补凭凭据找回原格 →
装配期按地址挑账本，连不上只告警 → 把两形态的四条退补路径改成凭据号 →
六个头改读全局剩余 → 补文档与验证脚本。

## Rule Boundary

| 规则 | 该拦 | 该放的例外 | 判定挂载点 |
|---|---|---|---|
| 共享账本计数 | 同一主体在所有副本上的合计超额 | 单副本内部并发（由原子动作保证不重复放行） | 端点首行 `_throttle` |
| 凭据退补 | 凭据不存在/已退过的重复退补 | 进程内实现的「尾扣」近似（单进程误差为零） | `_refund_safe` |
| 账本故障 | 不放行之外的任何动作（不写台账、不改响应形状） | Redis 抖动、连接超时、脚本错误 | `enforce` 的异常兜底 |

**等价执行路径**：非流式与流式都必须走同一个 `_throttle` 与同一个 `refund`——
两条路径若各写一套，流式那条迟早漏退补。

## Capabilities

- `gateway-rate-limit`（既有）：新增一条需求，描述跨副本账本与凭据退补。

## Impact

- 部署：需要 Redis（已有审计队列的同一套基础设施）；不配则退化为单进程。
- 性能：每请求多一次 Redis 往返，同机亚毫秒。
- 可观测：Redis 故障时日志有告警，额度头会回落到满额（fail-open 的必然表现）。

## 界面影响声明

无 —— 本仓无前端工程，本 change 不改任何界面。

## 拆分边界

不分拆：协议、两个实现、接线与文档是同一个语义变更的四段，拆开会让中间态「协议改了但调用点没改」无法通过测试。