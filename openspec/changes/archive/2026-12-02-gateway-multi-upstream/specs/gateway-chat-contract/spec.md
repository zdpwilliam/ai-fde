## ADDED Requirements

### Requirement: 路由理由随响应头下发

推理响应 **MUST** 始终下发 `X-Gateway-Route-Reason`，值为本次路由判定的中文理由，并按 UTF-8 percent-encoding 传输；**MUST NOT** 把该理由放进响应体。

#### Scenario: 常规路由也下发理由
- **WHEN** 客户端调用 `POST /v1/chat/completions`，路由判定为常规 awq 路径
- **THEN** 响应头含 `X-Gateway-Route-Reason`，解码后为常规路径的判据原文

#### Scenario: 降级时理由含降级说明
- **WHEN** 路由判定为 bf16 但 bf16 上游未配置
- **THEN** `X-Gateway-Route-Reason` 解码后同时含原判据与「已降级回 awq」

#### Scenario: 响应体不含理由字段
- **WHEN** 客户端检查任意一次推理响应的响应体
- **THEN** 顶层键中不含 `route` / `route_reason`，理由只出现在响应头
