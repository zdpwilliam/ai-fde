## MODIFIED Requirements

### Requirement: 用量口径

用量字段 **MUST** 按「上游真值优先、估算兜底」口径表述：能取到上游 `usage` 时 **MUST** 采用其
`prompt_tokens` 与 `completion_tokens`；取不到时 **MUST** 回落为估算，且 **MUST** 在台账标记来源为估算。
文档与测试 **MUST** 同此口径。

#### Scenario: 用量字段存在且类型正确

- **WHEN** 客户端读取非流式响应的 `usage` 或流式末帧的 `usage`
- **THEN** 三个字段均为非负整数，`total_tokens` 等于 `prompt_tokens + completion_tokens`

#### Scenario: 口径声明与文档一致

- **WHEN** 评审对照接口说明与 `docs/` 中的用量描述
- **THEN** 两处均表述为「取到上游用量时用真值、取不到时估算」，且不再出现「用量一律为估算值」的表述

#### Scenario: 估算情形可追溯

- **WHEN** 一次请求的用量由估算得出
- **THEN** 台账该行 `tokens_source` 为 `estimate`，评审据此可判断该数不可直接用于结算
