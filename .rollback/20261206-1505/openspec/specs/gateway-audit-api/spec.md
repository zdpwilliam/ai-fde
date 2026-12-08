# gateway-audit-api Specification

## Purpose

网关的审计读取面：台账查询、验链结论与导出件三件事。成功响应形状刻意不跟随 OpenAI 的 chat 形状——审计没有对应的标准形状，硬套只会让人误以为能解析；但失败响应仍走全站统一的错误层，所以调用方只需要一套错误处理。导出件另有一层要求：能被一个不依赖本服务代码、不联网的工具独立复算验链。

## Requirements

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

### Requirement: 审计接口错误体归属统一错误层

审计接口的成功形状 **MUST NOT** 跟随 OpenAI 的 chat 形状，但其失败响应 **MUST** 与其它端点同属一个统一错误层。

#### Scenario: 权限不足
- **WHEN** 无 `audit:read` 权限的客户端调用 `GET /v1/audit` 或 `GET /v1/audit/verify`
- **THEN** 状态 403，响应体为 `{"error":{"message","type":"permission_error","code":"permission_denied","param"}}`

#### Scenario: 形状不跟随标准失败形状的地方有明确标注
- **WHEN** 评审对照 `design.md` 的能力边界说明与两个审计端点的成功响应
- **THEN** 文档明确写出「审计接口形状不跟随 OpenAI 标准，理由是无对应标准形状；其错误响应仍走统一错误层」，且实施中未对成功响应做任何字段重命名

### Requirement: 导出件形状与自证完整

`GET /v1/audit/export` **MUST** 输出 NDJSON：首行为 meta 对象，其后每行一条完整台账记录；meta **MUST** 含格式版本、生成时间、过滤回显、条数、首条与末条 `row_hash`、待补条数。导出件 **MUST NOT** 裁剪任何字段，也 **MUST NOT** 含尚未接链的待补记录。

#### Scenario: 导出件可被逐行复算
- **WHEN** admin 调用导出端点且台账中有若干条记录
- **THEN** 首行为 meta 对象且 `format_version` 为整数、`count` 等于后续记录行数、`first_row_hash` 与 `last_row_hash` 分别等于首行与末行的 `row_hash`；其后每行是完整记录，包含 `id` / `prev_hash` / `row_hash` 与全部业务字段

#### Scenario: 待补记录不进导出件
- **WHEN** 主库不可用期间产生了 3 条待补记录，随后主库恢复但尚未补录
- **THEN** 导出件中不出现这 3 条记录，meta 的 `pending` 为 `3`

#### Scenario: 时间范围左闭右开
- **WHEN** 客户端传入 `since` 与 `until` 且两者构成合法区间
- **THEN** 导出件只含 `ts >= since` 且 `ts < until` 的记录，meta 的 `filter` 回显这两个值，且不出现等于 `until` 的记录

#### Scenario: 区间非法被拒
- **WHEN** 客户端传入非数字参数或 `since >= until`
- **THEN** 状态 400，错误体 `code` 为 `invalid_request` 且 `param` 指向出错的参数名，不产生任何导出字节

#### Scenario: 非管理员不可导出
- **WHEN** 具备 `audit:read` 但不具备 admin 角色的主体调用导出端点
- **THEN** 状态 403，错误体 `code` 为 `permission_denied`

### Requirement: 独立验链结论可离线复算

导出件 **MUST** 能被一个不导入本服务代码、不访问网络的工具独立校验；该工具 **MUST** 逐行复算并报告首个不一致的位置，且 **MUST** 支持跨导出件的接续检查。

#### Scenario: 完整导出件验链通过
- **WHEN** 用 `scripts/audit_verify.py` 校验一份未被动过的导出件
- **THEN** 退出码为 `0`，输出含 `ok` 与校验过的行数，且不出现任何「不一致」字样

#### Scenario: 篡改一行被定位
- **WHEN** 导出件中某条记录的任一受保护字段被改动后重新校验
- **THEN** 退出码非 `0`，输出指出该记录的 `id` 或行号，并说明是哪一步复算对不上

#### Scenario: 跨件接续校验
- **WHEN** 同一台账被分成两份导出，后一份的 `since` 等于前一份的 `until`
- **THEN** 把两份依次传给验链工具时，能验证「后件首行的 `prev_hash` 等于前件 meta 的 `last_row_hash`」，接续缺口会被报告

#### Scenario: 验链工具不依赖本项目
- **WHEN** 检查 `scripts/audit_verify.py` 的导入语句
- **THEN** 只出现标准库模块，不出现 `gateway` 或任何第三方包
