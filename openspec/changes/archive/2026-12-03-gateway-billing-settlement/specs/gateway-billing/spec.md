# gateway-billing Specification

## Purpose

让每个请求在台账里留下一笔可复算、可解释的钱：金额按当时单价算出并快照，改价不追溯旧账；
计费只看「推理是否真的发生」，不看传输形态。

## ADDED Requirements

### Requirement: 计费金额的口径与精度

系统 MUST 按「输入 token × 输入单价 + 输出 token × 输出单价」计算每次请求的费用，单价单位为元/百万 token。金额 MUST 以整数微元存储与运算，MUST NOT 使用浮点小数；每行 MUST 记录当时的两个单价，使改价后旧账仍可复算。

#### Scenario: 加权口径按手算一致

- **WHEN** 输入 1000 token、输出 500 token，输入价 2 元/百万、输出价 8 元/百万
- **THEN** `cost_micros` 为 6000（(1000×2 + 500×8)/1e6 元 = 0.006 元）

#### Scenario: 改价后旧行不变

- **WHEN** 写完一行后把两个单价配置改成 10 倍并重启
- **THEN** 该行的 `cost_micros` 与两个单价快照都不变，新请求按新价计

#### Scenario: 零用量

- **WHEN** 输入与输出用量都为 0
- **THEN** `cost_micros` 为 0，状态仍为实结或暂估（取决于用量来源），不记为未计费

### Requirement: 计费边界

只有推理实际发生才计费。系统 MUST NOT 对输入被拦、上游失败、审计不可用的请求计费（金额为 0 且状态为未计费）；输出被内容过滤的请求 MUST 按实际发生的用量计费；上游未报用量的行 MUST 计费并标为暂估。

#### Scenario: 输入被拦不计费

- **WHEN** 请求因输入命中禁词返回 400
- **THEN** 不产生台账行，也不产生任何计费记录

#### Scenario: 输出被拦仍计费

- **WHEN** 输出命中过滤、返回 200 且内容替换为拦截提示
- **THEN** 该行有非零用量与金额，`cost_status` 为实结或暂估

#### Scenario: 上游失败不计费

- **WHEN** 上游返回 5xx 或连接失败，网关回 502
- **THEN** 该行金额为 0、`cost_status` 为 `not_billed`

#### Scenario: 估算行标暂估

- **WHEN** 上游未回报用量，用量由字数估算得出
- **THEN** `cost_status` 为 `estimated`，金额按估算用量计算

### Requirement: 计费列与哈希不变量

台账 MUST 新增费用、两个单价与结算状态四列。这四列 MUST NOT 参与哈希链计算，`prev_hash` 与 `row_hash` 的输入列集合 MUST 保持不变；缺少这四列的旧行 MUST 仍能通过验链。

#### Scenario: 旧链仍可验

- **WHEN** 台账中前几行是加列之前写入的、不含计费列
- **THEN** `GET /v1/audit/verify` 返回 `ok=true`，且导出件可被独立验链脚本复算通过

#### Scenario: 篡改费用不改变链结论

- **WHEN** 某行的 `cost_micros` 被就地修改
- **THEN** 验链仍为 `ok=true`——该列不在保护集内，这是「费用可重算」换来的取舍

#### Scenario: 导出件含计费列

- **WHEN** 导出已进链的行
- **THEN** 每条记录含四个计费列，且与台账值一致

### Requirement: 租户用量汇总

`GET /v1/usage` MUST 按租户与时间窗汇总请求数、输入与输出用量、费用合计。金额 MUST 同时给出整数微元与字符串元。租户 MUST 只能读自己的汇总，admin MAY 指定租户，auditor MUST 被拒绝。

#### Scenario: 租户查看自己

- **WHEN** 租户用自己令牌查询
- **THEN** 返回自己的请求数、用量与金额，`sub` 等于令牌主体

#### Scenario: 租户越权被拒

- **WHEN** 租户在查询参数里指定别人的 `sub`
- **THEN** 返回 403 `permission_denied`

#### Scenario: 审计员被拒

- **WHEN** auditor 令牌调用汇总入口
- **THEN** 返回 403 `permission_denied`，且不返回金额

#### Scenario: 空窗口

- **WHEN** 时间窗内没有任何台账行
- **THEN** 请求数与用量为 0，`cost_micros` 为 0，`cost_yuan` 为 `"0.000000"`

#### Scenario: 窗口非法

- **WHEN** `since` 大于等于 `until`
- **THEN** 返回 400 `invalid_request` 且 `param` 指向出错的参数
