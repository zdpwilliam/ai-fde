# Tasks — gateway-billing-settlement

> **完成状态（2026-12-03）**：证据：449 项 pytest / verify 十段 / demo 十三场景（场景 13 实测 62 次请求、29990 微元）。

## 1. 计价内核与台账列

- [x] 1.1 `gateway/billing.py`：`PriceBook.from_env()`（三键、非法回落、告警）、`charge()` 整数微元计价 `[spec:gateway-billing#计费金额的口径与精度]`
- [x] 1.2 `gateway/audit/store.py` + `deploy/pg/init/01-audit.sql`：四列、默认值、迁移注释、`(actor, ts)` 索引 `[spec:gateway-billing#计费列与哈希不变量]`
- [x] 1.3 `tests/test_billing.py`：加权手算、改价不变、零用量、非法配置回落、四舍五入边界 `[spec:gateway-billing#计费金额的口径与精度]`
- [x] 1.4 质量门：`compileall` + `pytest tests/test_billing.py` 通过

## 2. 两形态计费与租户汇总

- [x] 2.1 `gateway/main.py`：非流式与流式在「推理已发生」分支算钱并随台账落库，失败分支写 `not_billed` `[spec:gateway-billing#计费边界]`
- [x] 2.2 `gateway/audit/store.py::aggregate_usage` + `GET /v1/usage`（权限 D133、窗口语义、金额双表示） `[spec:gateway-billing#租户用量汇总]`
- [x] 2.3 测试：`tests/test_gateway.py` 补计费断言与汇总入口四例（自己、越权、auditor、空窗口/非法窗口） `[spec:gateway-billing#租户用量汇总]`
- [x] 2.4 `tools/demo_flow.py`：场景 13「这次请求花了多少钱」
- [x] 2.5 文档与配置：`docs/00-decisions.md` E17 + 变更记录、`docs/README.md` 缺口 17、`docs/02-compliance-lab.md` 新增「账单与审计的边界」、`.env.example` 三键
- [x] 2.6 `scripts/verify.sh`：三键存在性、四列存在于建表脚本、`/v1/usage` 路由存在、阈值同步
- [x] 2.7 质量门：全量 `pytest`、`bash scripts/verify.sh`、`bash scripts/demo.sh` 十三场景
