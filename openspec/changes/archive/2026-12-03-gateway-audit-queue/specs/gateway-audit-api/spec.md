# gateway-audit-api Specification（变更）

## MODIFIED Requirements

### Requirement: 验链结论形状冻结

`GET /v1/audit/verify` **MUST** 返回固定六字段 `ok`、`checked`、`first_bad_index`、`first_bad_id`、`reason`、`message`，另加 `pending` 共七字段。

`pending` 表示**尚未进链的条数**，其值 **MUST** 为「本地待补文件条数 + 队列中未被消费条数」之和；`ok` 只描述已进链部分的链自洽性，**MUST NOT** 因 `pending` 大于 0 而变为 `false`。该值在主库不可用时 **MUST** 仍能返回。

#### Scenario: 台账未被篡改

- **WHEN** 台账链自洽且无待补
- **THEN** `ok` 为 `true`，`checked` 等于行数，`pending` 为 `0`

#### Scenario: 台账被篡改

- **WHEN** 中间某行被改动
- **THEN** `ok` 为 `false`，`first_bad_index` 指向首个坏行

#### Scenario: 空台账

- **WHEN** 台账为空
- **THEN** `ok` 为 `true`，`checked` 为 `0`，`pending` 为 `0`

#### Scenario: 链完整但仍有账在外

- **WHEN** 已进链部分自洽，本地待补有 7 条
- **THEN** `ok` 为 `true` 且 `pending` 为 `7`

#### Scenario: 两级待补合并计数

- **WHEN** 本地待补有 2 条、队列有 5 条未消费
- **THEN** `pending` 为 `7`，`ok` 仍只反映已进链部分

#### Scenario: 主库不可用时仍给出待补

- **WHEN** 主库写入失败、待补分别落在队列与本地文件
- **THEN** 验链接口仍能返回 `pending` 且其值等于两处之和
