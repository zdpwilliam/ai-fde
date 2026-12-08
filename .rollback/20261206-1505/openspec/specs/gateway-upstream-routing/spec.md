# gateway-upstream-routing Specification

## Purpose

让「路由」真的决定请求发往哪台上游，而不是只换个模型名：端点即上游注册表的键，
回退阈值与上游地址各只有一处来源，bf16 未配置时降级可见、上游失败时不隐式切换。

## Requirements

### Requirement: 按路由端点选址

网关 **MUST** 依据路由判定的端点（`awq` / `bf16`）从上游表中选出目标地址，**MUST NOT** 把所有推理请求固定发往同一地址；同一次判断 **MUST** 对非流式与流式两种形态给出相同结果。

#### Scenario: 常规请求发往 awq 上游
- **WHEN** 请求未触发任何回退条件，路由判定端点 `awq`
- **THEN** 上游收到的请求来自 awq 地址，响应头 `X-Gateway-Route` 为 `awq`，且 `tools/fake_upstream.py` 在响应中报告的 `served_by` 为 awq 侧实例名

#### Scenario: 结构化输出发往 bf16 上游
- **WHEN** 请求带 `response_format` 且 `type` 为 `json_schema`，路由判定端点 `bf16`
- **THEN** 上游收到的请求来自 bf16 地址，响应头 `X-Gateway-Route` 为 `bf16`，`served_by` 为 bf16 侧实例名，且载荷 `model` 与 bf16 模型名一致

#### Scenario: 流式与非流式同端点
- **WHEN** 同一份请求分别以 `stream=false` 与 `stream=true` 发出，两者都触发长上下文回退
- **THEN** 两次响应头 `X-Gateway-Route` 都为 `bf16`，且都未发往 awq 地址

### Requirement: 缺配置时降级并标明

只配置了 awq 上游地址而路由判定 `bf16` 时，网关 **MUST** 降级为 awq 并在路由理由中标明降级，**MUST NOT** 因此拒绝启动或直接返回错误。

#### Scenario: bf16 地址缺失时降级
- **WHEN** 未配置 bf16 地址，请求因带 `tools` 触发结构化回退
- **THEN** 请求发往 awq 上游，状态 200，`X-Gateway-Route` 为 `awq`，`X-Gateway-Route-Reason` 解码后含「已降级回 awq」

#### Scenario: 两端点齐备时不降级
- **WHEN** awq 与 bf16 地址都配置齐全，请求带 `json_schema`
- **THEN** 请求发往 bf16 上游，理由头解码后为结构化输出的判据原文，不含「降级」字样

### Requirement: 回退阈值来自配置

回退阈值 **MUST** 取自配置项 `FALLBACK_TOKEN_THRESHOLD`，缺省 8192；取值非法或为负时 **MUST** 回落缺省并记录告警，**MUST NOT** 静默采用非法值。

#### Scenario: 配置覆盖阈值
- **WHEN** `FALLBACK_TOKEN_THRESHOLD` 配为 10，请求 `prompt_tokens` 为 11
- **THEN** 路由判定 `bf16`，理由头含「长上下文」且引用配置的 10

#### Scenario: 非法值回落并告警
- **WHEN** `FALLBACK_TOKEN_THRESHOLD` 配为 `abc` 或负数
- **THEN** 网关启动成功、阈值仍为 8192，并记录一条告警；该请求不因配置非法而失败

### Requirement: 上游失败不切换

选中的上游调用失败时，网关 **MUST** 返回 502 `upstream_error`，**MUST NOT** 改用另一台上游重试；错误 `message` **MUST** 含本次目标地址。

#### Scenario: 上游失败返回 502 且带地址
- **WHEN** 选中的上游连接失败或返回 5xx
- **THEN** 状态 502，`error.code` 为 `upstream_error`，`error.message` 含该端点的目标地址

#### Scenario: 另一台上游未被调用
- **WHEN** 一次请求因上游失败返回 502
- **THEN** 另一台上游收到的请求数为 0（不存在隐式切换）
