# gateway-usage-accounting Specification

## Purpose

把网关的 token 用量从「字数估算」升级为「可结算」：能取到上游真值时用真值，取不到时才估算，
且每一行台账都写明本次用的是哪一种，让对账人能判断这个数能不能直接入账。

## Requirements

### Requirement: 用量优先采用上游真值

网关 **MUST** 优先采用上游响应中的 `usage.prompt_tokens` 与 `usage.completion_tokens` 作为本次请求的用量；
仅当上游未提供该字段时，**MUST** 回落为估算。

#### Scenario: 非流式响应带上游用量

- **WHEN** 客户端以 `stream=false` 调用 `POST /v1/chat/completions`，上游响应含 `usage.prompt_tokens=37`、`usage.completion_tokens=12`
- **THEN** 响应体 `usage.prompt_tokens` 为 37、`completion_tokens` 为 12、`total_tokens` 为 49，台账该行 `tokens_in=37`、`tokens_out=12`、`tokens_source="upstream"`

#### Scenario: 流式末帧带上游用量

- **WHEN** 客户端以 `stream=true` 调用，上游末帧 `usage` 含 `prompt_tokens=41`、`completion_tokens=8`
- **THEN** 收流审计行 `tokens_in=41`、`tokens_out=8`、`tokens_source="upstream"`，末帧 `usage` 同样是这三个数

#### Scenario: 上游不提供用量

- **WHEN** 上游响应不含 `usage` 字段
- **THEN** 两个数按字符估算，响应仍为 200，台账该行 `tokens_source="estimate"`

#### Scenario: 上游只提供一半用量

- **WHEN** 上游响应含 `completion_tokens` 但没有 `prompt_tokens`
- **THEN** 整条记为估算（`tokens_source="estimate"`），不使用那一半真值把整行标成 `upstream`

### Requirement: 用量来源进台账且不破坏既有链

台账 **MUST** 记录本次用量的来源（取值仅 `upstream` 或 `estimate`）与输出用量，两者 **MUST** 参与行哈希计算；
新增字段之前写入的旧行不含这两个键，因哈希按「该行自己的键」计算，旧链仍能通过验链。

#### Scenario: 新列存在且取值受限

- **WHEN** 客户端查询 `GET /v1/audit`
- **THEN** 每个 `items` 元素含 `tokens_source`，取值为 `upstream` 或 `estimate` 之一

#### Scenario: 旧台账仍可验链

- **WHEN** 台账中同时存在写入时没有该字段的旧行与带该字段的新行，随后调用 `GET /v1/audit/verify`
- **THEN** 结论 `ok` 为 true，`checked` 等于总行数，`first_bad_index` 为空

### Requirement: 客户端自报的 token 数只用于预扣

请求体的 `prompt_tokens` **MUST** 只作为调用上游前的额度预扣依据；台账与响应体中的输入用量 **MUST** 使用结算值，
**MUST NOT** 直接采用自报值。

#### Scenario: 自报值与真值冲突

- **WHEN** 请求体 `prompt_tokens` 报 100，上游返回 `usage.prompt_tokens=37`
- **THEN** 响应体 `usage.prompt_tokens` 为 37，台账 `tokens_in=37`，两处都不是 100

#### Scenario: 自报值仍影响预扣

- **WHEN** 请求体 `prompt_tokens` 报 100、`max_tokens` 为 50，上游返回 `usage.prompt_tokens=37`、`completion_tokens=12`
- **THEN** 预扣按 150 计、结算时按 49 退补，额度头反映退补后的真实剩余
