# Tasks — gateway-weighted-routing

> **完成状态（2026-12-03）**：证据：449 项 pytest（含 40 主体分布）/ verify 十段 / demo 十四场景（场景 14 同主体 6 次全落 bf16）。

## 1. 权重解析与分桶内核

- [x] 1.1 `gateway/router/weights.py`：`parse_weights`（非负整数、归一、非法回退、全零）、`pick_endpoint`（`sha256(sub)` 落桶） `[spec:gateway-weighted-routing#权重配置校验与回退]`
- [x] 1.2 `gateway/router/fallback.py`：`RouteRequest` 加 `sub`；`RouterPolicy` 加归一后的权重；`plan` 在默认分支按权重选址，规则优先不变 `[spec:gateway-weighted-routing#规则优先于权重]`
- [x] 1.3 `tests/test_router.py`：比例近似、同租户稳定、零权、非法回退、bf16 未配置归零、规则优先 `[spec:gateway-weighted-routing#权重分流与租户粘性]`
- [x] 1.4 质量门：`pytest tests/test_router.py` 通过

## 2. 装配、观测与演示

- [x] 2.1 `gateway/main.py`：装配期读 `ROUTE_WEIGHTS`、bf16 未配置时掩码归零、`_prepare_chat` 传 `sub`、理由文本带权重来源 `[spec:gateway-weighted-routing#权重分流与租户粘性]`
- [x] 2.2 `tests/test_gateway.py`：权重命中 bf16、理由含权重、失败 502 不切换且另一端零请求 `[spec:gateway-weighted-routing#灰度失败语义]`
- [x] 2.3 `tools/demo_flow.py`：场景 14「灰度分布」——固定租户集合跑 40 次，统计两端计数
- [x] 2.4 文档与配置：`docs/00-decisions.md` E18 + 变更记录、`docs/README.md` 缺口 18、`docs/02-compliance-lab.md` 路由一节补权重、`.env.example` 加 `ROUTE_WEIGHTS`
- [x] 2.5 `scripts/verify.sh`：`ROUTE_WEIGHTS` 键与代码读取检查、阈值同步
- [x] 2.6 质量门：全量 `pytest`、`bash scripts/verify.sh`、`bash scripts/demo.sh` 十四场景
