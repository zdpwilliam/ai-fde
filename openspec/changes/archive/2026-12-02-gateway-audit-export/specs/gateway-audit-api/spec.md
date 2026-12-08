## ADDED Requirements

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
