# gateway-audit-api Specification（delta）

## Purpose

为审计接口的读取侧补充「续验」这一维度：验链结论在原有七字段上增加 `last_id`，
并允许客户端用 `after_id` 从上次结束处继续。形状冻结的其余部分不变。

## MODIFIED Requirements

### Requirement: 验链结论形状冻结

`GET /v1/audit/verify` **MUST** 返回固定七字段 `ok`、`checked`、`first_bad_index`、`first_bad_id`、
`reason`、`message`、`pending`，并 **MUST** 再增 `last_id`（本次验到的最大行号，空台账为 `0`）。
可选查询参数 `after_id` **MUST** 为左开：只校验 `id` 严格大于它的行；`pending` 语义不变。

#### Scenario: 台账未被篡改

- **WHEN** 台账链自洽且无待补
- **THEN** `ok` 为 `true`，`checked` 等于行数，`pending` 为 `0`，`last_id` 等于末行 `id`

#### Scenario: 台账被篡改

- **WHEN** 中间某行被改动
- **THEN** `ok` 为 `false`，`first_bad_index` 指向首个坏行

#### Scenario: 空台账

- **WHEN** 台账为空
- **THEN** `ok` 为 `true`，`checked` 为 `0`，`pending` 为 `0`，`last_id` 为 `0`

#### Scenario: 链完整但仍有账在外

- **WHEN** 已进链部分自洽，本地待补有 7 条
- **THEN** `ok` 为 `true` 且 `pending` 为 `7`

#### Scenario: 两级待补合并计数

- **WHEN** 本地待补有 2 条、队列有 5 条未消费
- **THEN** `pending` 为 `7`，`ok` 仍只反映已进链部分

#### Scenario: 主库不可用时仍给出待补

- **WHEN** 主库写入失败、待补分别落在队列与本地文件
- **THEN** 验链接口仍能返回 `pending` 且其值等于两处之和

#### Scenario: 从上次结束处续验

- **WHEN** 客户端第一次调用返回 `last_id = 100000`，随后以 `after_id=100000` 再次调用
- **THEN** 第二次的 `checked` 只计入 `id > 100000` 的行，两次结论拼接后与一次全量验链一致

#### Scenario: after_id 越界

- **WHEN** 客户端传入大于当前最大 `id` 的 `after_id`
- **THEN** 状态 200，`checked` 为 `0`，`ok` 为 `true`，`last_id` 等于传入值
