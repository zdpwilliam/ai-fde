## Context

路由策略（决策 B5）从第一天起就存在，也一直在做判断——但判断结果只用来选模型名，从不用来选地址。`gateway/main.py:230` 构造单个 `HttpxUpstream`，`.env.example:34` 的 `BF16_BASE_URL` 与 `:33` 的 `FALLBACK_TOKEN_THRESHOLD` 两个键零引用。于是「回退」在演示里只体现为一个响应头。

## Goals / Non-Goals

- 目标：路由结果真正决定请求发往哪台机器；缺配置时降级可见；阈值来自配置；失败文案能定位目标。
- 非目标：跨上游重试与熔断、按比例灰度、启动探活、新错误码、PG 侧的模型注册表。

## Decisions

### 决策 1：上游表按端点索引，而不是给上游加参数

`Upstream` 协议保持 `chat(payload)` / `stream_chat(payload)` 两方法不变，注册表是 `Dict[str, Upstream]`。理由：协议是被 4 个测试替身与 2 条调用路径消费的稳定边界，为了多一个参数去改它，等于让每个替身都记住一个与它无关的概念。

### 决策 2：缺配置降级，而不是拒绝启动

单实例本地运行（只配 awq 地址）是本仓的常态：`scripts/demo.sh`、全部测试、无 GPU 演示都依赖它。若缺 bf16 就拒绝启动，等于把默认路径变成异常路径。降级必须可见——靠理由头，而不是靠日志。

### 决策 3：本轮不切换

切换涉及重试计费、额度退补、审计行数与流式已发字节四件事，任何一件没定清都会变成说不明白的账。本轮把「选对机器」做扎实，切换另开一轮。

### 决策 4：阈值只有一个来源

`RouterPolicy.threshold_tokens` 保留字段，但**装配期**必须由环境变量填充；不在 `RouterPolicy` 里再放一个 `from_env()`，避免出现两条读配置的路径。

### 决策 5：理由头始终下发

与 `X-Gateway-Filter` 的 `clean` 始终下发同一取向：客户端不必区分「有理由」与「没理由」两种响应形态。代价是常规请求多一个约 60 字节的头。

## Data Model

- `Server.upstreams: Dict[str, Upstream]`（键 `awq` / `bf16`），`Server.upstream` 保留为默认上游（`awq`），`build_server` 用它填 `upstreams["awq"]`。
- `_Prepared` 增 `endpoint: str`（`awq` / `bf16`，降级后为 `awq`）与 `route_reason: str`（中文原文，降级时拼接说明）。
- `contract.HEADER_ROUTE_REASON = "X-Gateway-Route-Reason"`。
- 无新增持久化结构；台账 `model` 字段已能反映实际模型，无需新列。

## Rule Boundary Attachment

| 规则 | 挂载点 | 为什么挂这里 |
| --- | --- | --- |
| 按端点选址 | `_prepare_chat` 产出端点 → 调用处索引注册表 | 路由决策只发生一次，选址必须复用同一份结果，不能各形态各算一遍 |
| 缺配置降级 | `build_server` 装配期判定 + `_prepare_chat` 拼接理由 | 装配期知道哪些端点存在；理由要在决策点拼接才能带原判据 |
| 阈值来源 | `build_server` | 配置只在启动时读一次，避免每请求读环境变量 |
| 不切换 | 上游调用异常处（现状即如此） | 保持现状即满足，不需要新代码，但需要测试锁住 |

## Interface & Implementation Mapping（界面与实现映射）

| 对外可见面 | 实现位置 |
| --- | --- |
| `X-Gateway-Route` = 实际端点 | `contract.headers(route=prep.endpoint)` |
| `X-Gateway-Route-Reason` = 理由 | `contract.headers(route_reason=prep.route_reason)`，percent-encode |
| 502 带地址 | `_fault(502, CODE_UPSTREAM_ERROR, f"上游 {endpoint} 不可用（{base_url}）：{exc}")` |
| 演示的「谁答的」 | `tools/fake_upstream.py` 的 `FAKE_NAME` → 响应 `served_by` |

## Risks / Trade-offs

| 风险 | 影响 | 缓解 |
| --- | --- | --- |
| `X-Gateway-Route` 语义从「意图」变「实际」 | 若有外部消费者按旧语义记账会错位 | 语义变更写进台账 E14 与 README 缺口；仓内无此类消费者（已 grep） |
| 降级静默（不报错） | 配置错了要读头才知道 | 理由头含「已降级回 awq」；`verify.sh` 不检查运行期配置 |
| 理由头体积（中文 percent-encode） | 每个响应多约 60–120 字节 | 可接受；若再加第五个头应改为结构化单头 |
| 注册表 key 拼错 | 静默降级 | 端点常量集中在 `router/fallback.py` 的 `RouteDecision.endpoint` |

## Migration Plan

无数据迁移。改动全部在进程内装配；`.env.example` 已有两个键，只补注释。回滚：`.rollback/<时间戳>/` 覆盖回 `gateway/ tests/ tools/ scripts/ docs/` 并重启。

## Open Questions

- BF16 实例的模型名是否该由 `/v1/models` 探得，而不是配置写死（当前 `model_bf16` 是配置）。
- 若将来接第三台上游（如 FP8 或外部 API），注册表的键是否需要与 `router` 的判据解耦。
- 跨上游重试一旦要做，「已向客户端发出的字节」如何界定（流式首帧前 / 后）。
