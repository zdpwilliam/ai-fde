# Tasks — gateway-distributed-rate-limit

> 状态：2026-12-05 已完成并归档。证据：pytest 477 passed / 3 skipped；`bash scripts/verify.sh` 十段 OK；
> `bash scripts/demo.sh` 十四个场景全过；`scripts/check_spec.py` 报 `delta 0 / base 10`。
> 实施期三处细化：① `enforce` / `refund` / `peek` 全链路改 async（共享账本要走网络，进程内实现是同步的，
> 用 `await_maybe` 统一）；② 流式 `finally` 里不能 await，断流的「退用量 + 补收口审计」合并进独立任务 `_abort_stream`；
> ③ 凭据号贯穿「判定产出 → 退补消费」两端，退补才能回到原格。

## 1. 凭据号与共享账本

- [x] 1.1 `gateway/limit/limiter.py`：`LimitDecision` 加 `charge_id`；`RateLimiter.refund(charge_id, tokens)`；进程内实现生成 `"{key}#{uuid}"` 并从 `#` 拆键退补 `[spec:gateway-rate-limit#跨副本共享账本与凭据退补]`
- [x] 1.2 `gateway/limit/redis_limiter.py`：`BucketStore` 协议、`RedisBucketStore`（判定脚本、退补脚本、键形与 TTL、哈希槽标签）、`RedisBucketLimiter`（快照映射、异常包装） `[spec:gateway-rate-limit#跨副本共享账本与凭据退补]`
- [x] 1.3 `gateway/limit/__init__.py`：导出两个新类型；`enforce` 不动（透传判定）
- [x] 1.4 `tests/test_limit_redis.py`：假账本覆盖「两副本合计」「超额拒绝不记账」「凭据退回原格」「重复退补空操作」「账本异常放行」「键形与 TTL」「快照映射」；假客户端断言脚本参数与键名
- [x] 1.5 质量门：`pytest tests/test_limit.py tests/test_limit_redis.py` 通过

## 2. 装配、接线、文档与验收

- [x] 2.1 `gateway/main.py`：按 `REDIS_URL` 装配共享账本（构造失败只告警退回进程内）；`_throttle` 透传 `charge_id`；四条退补路径改凭据号 `[spec:gateway-rate-limit#跨副本共享账本与凭据退补]`
- [x] 2.2 `tests/test_limit.py` 与 `tests/test_rate_limit.py`：退补调用点改签名，保持原有 23 + 13 项语义
- [x] 2.3 文档：`docs/00-decisions.md` 加 `E20` 与变更记录；`docs/README.md` 缺口 21（多副本需配 `REDIS_URL`，否则阈值放大）；`docs/02-compliance-lab.md` §4.6 补「全局额度与单进程额度」一段
- [x] 2.4 配置与验证：`.env.example` 加 `REDIS_URL`；`scripts/verify.sh` 加「`REDIS_URL` 被代码读取」「共享账本实现存在」「凭据号出现在协议与退补调用点」三项并同步阈值
- [x] 2.5 质量门：全量 `pytest`、`bash scripts/verify.sh`、`bash scripts/demo.sh` 十四场景不回归

## 3. 收口

- [x] 3.1 手工 archive：`gateway-rate-limit` base spec 追加本需求、Purpose 补「可共享账本」、移到 `openspec/changes/archive/2026-12-05-gateway-distributed-rate-limit`
- [x] 3.2 复跑 `scripts/check_spec.py` 与 `bash scripts/verify.sh`