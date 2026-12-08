> 状态：**已实施（2026-12-02）**。证据：`pytest` 365 项全绿（8.4s）；`scripts/verify.sh` 十段全 OK；
> `scripts/demo.sh` 十一场景全过（场景 5 实测「bf16 端点请求计数 0 → 1」）。
> 实施期两处细化：① 演进路线上写的是「按比例灰度」，本次只做「按端点选址 + 缺配置降级」，
> 灰度明确推后（D75/D76）；② `X-Gateway-Route-Reason` 是新增契约头而非可选调试字段（D78/D84），
> 因此快照的 `HEADERS_OF_INTEREST` 同步扩到 8 项、场景数仍 9。

# Tasks — gateway-multi-upstream

## 组 1 — 路由选址与降级

- [x] 1.1 `gateway/router/fallback.py`：`RouterPolicy` 阈值由装配期注入；`RouteDecision.endpoint` 作为唯一端点常量来源 `[spec:gateway-upstream-routing#按路由端点选址]`
- [x] 1.2 `gateway/contract.py`：新增 `HEADER_ROUTE_REASON` 与 `headers(route_reason=...)`，中文按 UTF-8 percent-encoding `[spec:gateway-chat-contract#路由理由随响应头下发]`
- [x] 1.3 `gateway/main.py`：`Server.upstreams` + `upstream=` 默认上游、`build_server` 读 `FALLBACK_TOKEN_THRESHOLD` 与 `BF16_BASE_URL`、`_Prepared` 增 `endpoint`/`route_reason`、两形态按端点取上游、502 文案带地址 `[spec:gateway-upstream-routing#按路由端点选址]` `[spec:gateway-upstream-routing#缺配置时降级并标明]` `[spec:gateway-upstream-routing#回退阈值来自配置]` `[spec:gateway-upstream-routing#上游失败不切换]`
- [x] 1.4 `tests/test_router.py` 补阈值来源两例；`tests/test_contract.py` 补理由头编码与缺失不发两例
- [x] 1.5 质量门：`compileall` + 组内 `pytest` 通过

## 组 2 — 全链一致（演示、文档、校验）

- [x] 2.1 `tests/test_gateway.py`：新增「结构化请求落到 bf16 替身」「缺 bf16 时降级并带理由」「502 带地址且另一台未被调用」三组 `[spec:gateway-upstream-routing#按路由端点选址]` `[spec:gateway-upstream-routing#缺配置时降级并标明]` `[spec:gateway-upstream-routing#上游失败不切换]`
- [x] 2.2 `tests/test_gateway_stream.py`：流式按端点选址与降级两例 `[spec:gateway-upstream-routing#按路由端点选址]`
- [x] 2.3 `tools/fake_upstream.py` 支持 `FAKE_NAME` 并在响应带 `served_by`；`scripts/demo.sh` 起两台（8100 awq / 8101 bf16）；`tools/demo_flow.py` 场景 5 断言 `served_by` 为 bf16 侧并打印理由头 `[spec:gateway-upstream-routing#按路由端点选址]`
- [x] 2.4 三份文档：`docs/00-decisions.md` E14 + 变更记录、`docs/README.md` 缺口、`docs/02-compliance-lab.md` 新增「路由与上游」节
- [x] 2.5 `scripts/verify.sh` 增「两个 env 均被代码读取」检查；快照 9 场景重生成（新增理由头）
- [x] 2.6 质量门：全量 `pytest` + `bash scripts/verify.sh` + `bash scripts/demo.sh`
