# gateway-weighted-routing Specification

## Purpose

让「换模型、换量化、换实例」可以从小比例开始：在两条路都走得通时按权重分流，
同一租户固定在同一侧，失败立刻暴露而不是被悄悄掩盖。

## ADDED Requirements

### Requirement: 权重分流与租户粘性

系统 MUST 在 `awq` 与 `bf16` 都可用时按配置权重分流。同一 `sub` MUST 由稳定哈希落到固定一侧，MUST NOT 因请求不同而随机跳变。权重 MUST 按总和归一，`0` 权重表示该侧不接新流量。

#### Scenario: 比例近似配置

- **WHEN** 权重为 90/10，用 400 个不同租户各发一次请求
- **THEN** 落在 bf16 的次数接近 40（允许统计波动），且每次理由头写明权重来源

#### Scenario: 同一租户稳定

- **WHEN** 同一租户连续发 10 次请求
- **THEN** 10 次都落在同一端点，`X-Gateway-Route` 不变

#### Scenario: 权重为零

- **WHEN** 权重把 bf16 设为 0
- **THEN** 没有任何请求被分到 bf16，理由头不含权重命中字样

### Requirement: 规则优先于权重

路由规则 MUST 先于权重判定：长上下文与结构化输出的请求 MUST 走 bf16，权重 MUST NOT 将其拉回 awq。权重只决定「规则未指定端点、且两路都可用」时的选址。

#### Scenario: 长上下文不受权重影响

- **WHEN** 权重为 100/0（全部 awq），请求 prompt 超过阈值
- **THEN** 请求仍走 bf16，理由以阈值判定为准

#### Scenario: 结构化输出不受权重影响

- **WHEN** 权重为 100/0，请求带 json_schema
- **THEN** 请求走 bf16，理由以结构化判定为准

#### Scenario: 普通请求按权重

- **WHEN** 权重为 90/10，请求既不过长也无结构化要求
- **THEN** 选址由租户哈希与权重决定

### Requirement: 权重配置校验与回退

权重 MUST 在启动时解析一次。非整数、负数或总和为 0 时 MUST 记录告警并退回「全部走默认端点」，MUST NOT 因此拒绝启动。`bf16` 未配置地址时其权重 MUST 视为 0。

#### Scenario: 非法权重回退

- **WHEN** `ROUTE_WEIGHTS` 为 `{"awq":-1,"bf16":"x"}`
- **THEN** 服务正常启动，请求全部走 awq，日志有告警

#### Scenario: 全零权重

- **WHEN** 权重为 `{"awq":0,"bf16":0}`
- **THEN** 全部走默认端点，不出现除零或空选址

#### Scenario: bf16 未配置

- **WHEN** 权重含 bf16 但未提供 bf16 地址
- **THEN** 权重自动归零，请求全部走 awq，理由写明「bf16 未配置」

### Requirement: 灰度失败语义

命中端点调用失败时系统 MUST 返回 502 并指明端点，MUST NOT 自动改投另一端点。错误响应 MUST 保留路由头，使排障能看出这次命中的是哪一侧。

#### Scenario: 命中端点失败

- **WHEN** 被权重选中的端点连接失败
- **THEN** 返回 502 `upstream_error`，错误体含端点名，另一端点未收到请求

#### Scenario: 失败不改变后续分桶

- **WHEN** 某租户的一次请求因端点失败返回 502
- **THEN** 该租户的下一次请求仍落在同一端点（粘性不因失败漂移）
