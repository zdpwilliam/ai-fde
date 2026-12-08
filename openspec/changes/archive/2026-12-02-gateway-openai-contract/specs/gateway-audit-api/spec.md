## ADDED Requirements

### Requirement: 审计查询形状冻结

`GET /v1/audit` 的响应形状本次 **MUST** 保持不变；其字段集与语义 **MUST** 在 spec 层冻结，防止后续重构顺手改动。

#### Scenario: 默认查询
- **WHEN** 具有 `audit:read` 权限的客户端调用 `GET /v1/audit` 且不带参数
- **THEN** 状态 200，响应体含且仅含顶层键 `items` / `total` / `limit` / `offset` / `chain`；`items` 为数组，每个元素含 `id` / `ts` / `request_id` / `actor` / `role` / `action` / `model` / `filter_verdict` / `status` / `chain_ok`；`chain` 为验链摘要对象；`limit` 与 `offset` 回显实际生效值

#### Scenario: 分页参数生效
- **WHEN** 客户端传入 `limit` 与 `offset`
- **THEN** `items` 长度不超过 `limit`，`offset` 回显传入值，`total` 为台账总条数（不受 `limit` 影响）

#### Scenario: 明文全文仅在显式开启时出现
- **WHEN** 服务以默认配置（未开启全文审计）运行
- **THEN** `items` 元素中不出现 `prompt_text` 与 `output_text`；**WHEN** 开启明文全文后调用，**THEN** 这两个字段出现且内容为完整明文

### Requirement: 验链结论形状冻结

`GET /v1/audit/verify` **MUST** 返回可机读的六字段结论，字段语义 **MUST** 在 spec 层冻结。

#### Scenario: 台账未被篡改
- **WHEN** 客户端调用 `GET /v1/audit/verify`
- **THEN** 状态 200，响应体含且仅含 `ok` / `checked` / `first_bad_index` / `first_bad_id` / `reason` / `message`；`ok` 为 `true`、`checked` 等于台账条数、`first_bad_index` 与 `first_bad_id` 为 `null`

#### Scenario: 台账被篡改
- **WHEN** 台账中第 N 行（`id` 为 X）的任一受保护字段被就地修改后调用验链
- **THEN** `ok` 为 `false`、`first_bad_index` 等于该行在链中的位置、`first_bad_id` 等于 X、`reason` 与 `message` 为非空字符串

#### Scenario: 空台账
- **WHEN** 台账为空时调用验链
- **THEN** 状态 200、`ok` 为 `true`、`checked` 为 0、`first_bad_index` 与 `first_bad_id` 为 `null`

### Requirement: 审计接口错误体归属统一错误层

审计接口的成功形状 **MUST NOT** 跟随 OpenAI 的 chat 形状，但其失败响应 **MUST** 与其它端点同属一个统一错误层。

#### Scenario: 权限不足
- **WHEN** 无 `audit:read` 权限的客户端调用 `GET /v1/audit` 或 `GET /v1/audit/verify`
- **THEN** 状态 403，响应体为 `{"error":{"message","type":"permission_error","code":"permission_denied","param"}}`

#### Scenario: 形状不跟随标准失败形状的地方有明确标注
- **WHEN** 评审对照 `design.md` 的能力边界说明与两个审计端点的成功响应
- **THEN** 文档明确写出「审计接口形状不跟随 OpenAI 标准，理由是无对应标准形状；其错误响应仍走统一错误层」，且实施中未对成功响应做任何字段重命名
