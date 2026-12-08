## Why

`X-Gateway-Route` 从契约落地起就不成立：路由判定 `bf16`，请求仍发往 `VLLM_BASE_URL`（AWQ 实例），载荷里的模型名却是 BF16 的。真实 vLLM 会 404；演示能过只因假上游不校验 model。同时 `.env.example` 里的 `FALLBACK_TOKEN_THRESHOLD` 与 `BF16_BASE_URL` 两个键零引用，而决策 B5 明文要求阈值「不得硬编码」。

## What Changes

1. 网关持有按端点索引的上游表，路由结果决定请求发给哪台机器。
2. `BF16_BASE_URL` 接上；未配置时运行期降级回 awq，不启动失败。
3. `FALLBACK_TOKEN_THRESHOLD` 接进路由策略；非法值回落默认并告警。
4. 新增响应头 `X-Gateway-Route-Reason`，始终下发，中文按 UTF-8 percent-encoding。
5. 上游失败时的 502 文案带上目标地址。
6. 假上游能自报身份（`served_by`），演示起两台证明请求真的换了机器。
7. `build_server` 保留 `upstream=` 作默认上游，新增 `upstreams=` 按端点覆盖。

## Related Surface（关联场景）

| 场景 | 入口 | 本 change 后 |
| --- | --- | --- |
| 常规请求走 awq | `POST /v1/chat/completions` | 发往 `VLLM_BASE_URL`，理由头为「常规请求…」 |
| 长上下文 / 结构化输出走 bf16 | 同上 | 发往 `BF16_BASE_URL`，理由头为对应判据 |
| bf16 未配置 | 同上 | 降级发往 awq，理由头写明降级 |
| 流式同一判断 | 同上（`stream=true`） | 与形态无关，按端点选址 |
| 选中的上游故障 | 同上 | 502 `upstream_error`，message 带地址 |
| 另一台上游 | — | 不会被调用（不切换） |

## 契约变更点（Contract Changes）

| 端点 | 变更 | 兼容性 |
| --- | --- | --- |
| `POST /v1/chat/completions`（非流式） | 新增响应头 `X-Gateway-Route-Reason` | 加头，不改体；`X-Gateway-Route` 语义由「意图」变为「实际」 |
| `POST /v1/chat/completions`（流式） | 同上 | 同上 |
| 错误响应（502） | `error.message` 含目标地址 | 文案变化，形状不变 |

`X-Gateway-Route` 的取值域不变（`awq` / `bf16`），变的是**这句话现在是真的**。

## Implementation Outline（实施逻辑）

1. 先承认头会撒谎的根因：路由结果只在内存里活一瞬，没人拿它去换地址。
2. 给网关一本电话簿：哪个端点在哪台机器，缺哪页就不许假装那台在。
3. 让路由结果只做一件事——翻电话簿取号码；取到就用，取不到退回默认那台并说明原因。
4. 把「为什么走这条」写进响应头，客户端拿到 `bf16` 就能确认自己真连上了 BF16。
5. 把阈值从代码里搬进配置，且只认一个来源，填错了告警而不是静默。
6. 让上游故障的报错带上「我打的是谁」，省掉排查时的猜。
7. 演示里起两台假上游，各自报名字，让客户端的响应里带着「谁答的」。
8. 收尾把文档、快照与校验脚本一起改，别让「已知缺口」落后于代码。

## Rule Boundary（规则边界）

| 规则 | 该拦 | 该放的例外 | 判定挂载点 |
| --- | --- | --- | --- |
| 按端点选址 | 路由判定 bf16 却发往 awq 地址 | 显式注入的测试替身（`upstreams=`）按注入值走 | `_prepare_chat` 产出端点 → 取上游 |
| 缺配置降级 | 不允许「以为走了 bf16、其实走 awq」且无痕迹 | 单实例本地运行（只配 awq 地址）合法 | 注册表缺 key → 降级 + 理由 |
| 阈值来源 | 代码内硬编码阈值 | 环境变量缺省时用 8192 | `build_server` 装配期 |
| 不切换 | 上游失败后偷偷换另一台 | 无（本轮不做切换） | 上游调用异常处 |

等价路径：`stream=true` 与 `stream=false` 必须给出同一个端点判断，不允许只在某一种形态里落地选址。

## Capabilities

### New Capabilities

- `gateway-upstream-routing`：按端点选址、缺配置降级、阈值来源、失败不切换。

### Modified Capabilities

- `gateway-chat-contract`：追加「路由理由随响应头下发」。

## Impact

- 代码：`gateway/router/fallback.py`（仅装配侧）、`gateway/contract.py`、`gateway/main.py`。
- 测试：新增两组选址/降级测试；快照 9 场景重生成；`tests/test_router.py` 补阈值来源。
- 演示：两台假上游、场景 5 断言 `served_by`。
- 文档：三份 + `.env.example` 注释 + `verify.sh` 一条检查。

## 界面影响声明

无。本仓无前端工程，改动只影响服务端行为与响应头。

## 拆分边界

不在本 change 内：跨上游重试与熔断、按比例灰度、启动探活、新错误码、PG 侧的模型注册表。
