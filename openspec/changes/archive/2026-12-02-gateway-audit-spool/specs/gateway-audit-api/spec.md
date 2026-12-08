## MODIFIED Requirements

### Requirement: 验链结论形状冻结

`GET /v1/audit/verify` **MUST** 返回可机读的七字段结论，字段语义 **MUST** 在 spec 层冻结；新增的 `pending` **MUST** 表示尚未补录进主库的记录数。

#### Scenario: 台账未被篡改
- **WHEN** 客户端调用 `GET /v1/audit/verify`
- **THEN** 状态 200，响应体含且仅含 `ok` / `checked` / `first_bad_index` / `first_bad_id` / `reason` / `message` / `pending`；`ok` 为 `true`、`checked` 等于台账条数、`first_bad_index` 与 `first_bad_id` 为 `null`、`pending` 为 `0`

#### Scenario: 台账被篡改
- **WHEN** 台账中第 N 行（`id` 为 X）的任一受保护字段被就地修改后调用验链
- **THEN** `ok` 为 `false`、`first_bad_index` 等于该行在链中的位置、`first_bad_id` 等于 X、`reason` 与 `message` 为非空字符串

#### Scenario: 空台账
- **WHEN** 台账为空时调用验链
- **THEN** 状态 200、`ok` 为 `true`、`checked` 为 0、`first_bad_index` 与 `first_bad_id` 为 `null`

#### Scenario: 链完整但仍有账在外
- **WHEN** 主库不可用期间产生了 7 条待补记录，随后主库恢复但尚未补录
- **THEN** `ok` 仍为 `true`（库内链自洽）、`checked` 为库内行数、`pending` 为 `7`——结论不被提升为「全部到账」
