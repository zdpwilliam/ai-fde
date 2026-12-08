# gateway-chat-contract Specification

## Purpose

网关对外暴露的推理契约：请求/响应形状、流式帧、过滤后的用户可见内容、错误层与审计串接，以 OpenAI 形状为形、以网关策略为实。

## Requirements

### Requirement: 非流式响应形状

`POST /v1/chat/completions`（非流式）的响应体 **MUST** 是标准 chat completion 对象，且 **MUST NOT** 携带网关自有字段。

#### Scenario: 正常问答
- **WHEN** 客户端提交 `stream` 未设置或为 `false` 的请求，输入与输出均未触发任何过滤判定
- **THEN** 响应状态为 200，响应体含且仅含顶层键 `id` / `object` / `created` / `model` / `choices` / `usage`；`object` 等于 `chat.completion`；`choices` 为长度 1 的数组，其元素含 `index=0` / `message` / `finish_reason`，`message` 含 `role="assistant"` 与 `content`（上游回答原文）；`usage` 含 `prompt_tokens` / `completion_tokens` / `total_tokens` 三个非负整数，且 `total_tokens` 等于前两者之和

#### Scenario: 响应体不得出现旧字段（反向断言）
- **WHEN** 客户端提交任意一次非流式请求（含被输出过滤替换为拦截文案的情形）
- **THEN** 响应对象的顶层键集合中不含 `content` / `route` / `route_reason` / `filter` / `audit_id` 中的任何一个

#### Scenario: 输出被判定违规但状态码仍为 200
- **WHEN** 上游返回的整段回答命中禁词
- **THEN** 响应状态仍为 200，`choices[0].message.content` 等于固定拦截文案，`choices[0].finish_reason` 等于 `content_filter`，响应头 `X-Gateway-Filter` 以 `blocked_output:` 开头并含命中词

### Requirement: 流式响应形状

`POST /v1/chat/completions`（流式）**MUST** 以 `text/event-stream` 逐帧下发标准 chunk，帧内 **MUST NOT** 携带网关自有字段。

#### Scenario: 正常流式下发
- **WHEN** 客户端提交 `stream=true` 的请求且全程未触发过滤
- **THEN** 响应状态为 200，`Content-Type` 以 `text/event-stream` 开头；每个 `data:` 帧解析为 JSON 后含 `id` / `object` / `created` / `model` / `choices`，`object` 等于 `chat.completion.chunk`，`choices[0]` 含 `index=0` 与 `delta`；末帧 `finish_reason` 等于 `stop` 并带 `usage` 三字段；随后出现 `data: [DONE]`

#### Scenario: 帧内不得出现旧字段（反向断言）
- **WHEN** 客户端读取任意一次流式请求的全部帧
- **THEN** 任一帧的顶层键集合中不含 `route` / `route_reason` / `filter` / `audit_id`，`choices[0]` 内不含 `content`（内容只出现在 `delta.content`）

#### Scenario: 响应头覆盖两种形态
- **WHEN** 客户端分别发起非流式与流式请求
- **THEN** 两次响应都带 `X-Gateway-Route`（值为 `awq` 或 `bf16`）与 `X-Gateway-Audit-Id`（十进制整数）；`X-Gateway-Filter` 在非流式下是终态判定串（`clean`，或以 `blocked_` / `pii:` 开头），在流式下是占位值 `streaming`——过滤终态要等流结束才知道，头在首字节前就得发出，写死一个「猜的结论」比占位更坏；流式的审计号指向**开流**那一行，收流行要等流结束才产生，两行靠 `request_id` 串接

### Requirement: 违规内容不得越过用户视野

流式判定 **MUST** 保证「用户没看过的文本不出网关」：只放行再往后接什么都拼不出禁词的尾部；命中 **MUST** 立即中断，并在末尾追加标记。

#### Scenario: 违规词出现在第 37 个字（演示契约）
- **WHEN** 上游按字符逐个下发一段文本，其第 1–36 字为干净前缀、第 37 字起构成禁词
- **THEN** 客户端累计收到的文本等于「前 36 字 + `[content_filtered]`」，其中不含禁词、不含第 37 字及之后的任何内容；末帧 `finish_reason` 等于 `content_filter`；流式响应头 `X-Gateway-Filter` 是占位值 `streaming`，命中词与判定类型见收流审计行的 `filter_verdict`（以 `blocked_output:` 开头并含命中词，按 UTF-8 percent-encoding 传输）

#### Scenario: 禁词被拆散在两个增量里
- **WHEN** 上游把同一个禁词拆成两个相邻 delta 下发（如前半段与后半段），且默认的逐增量判定未被调大
- **THEN** 客户端收到的文本仍不含该禁词，命中后只出现一枚 `[content_filtered]` 标记，其后不再有任何内容帧

#### Scenario: 干净的尾部必须放行（合法反例）
- **WHEN** 上游下发的文本尾部不构成任何禁词前缀（例如以完整短语结束）
- **THEN** 该尾部在本次流内即被下发，客户端不会因为「可能有后续」而看不到结论；`finish_reason` 等于 `stop`

#### Scenario: 仅 PII 命中不触发中断（合法反例）
- **WHEN** 流式内容只命中手机号或身份证号码，未命中禁词
- **THEN** 客户端收到的是脱敏后的文本（手机号换为 `[PHONE]`、身份证号换为 `[IDCARD]`），`finish_reason` 等于 `stop`，不出现 `[content_filtered]`

#### Scenario: 非流式路径上的 PII 命中同样脱敏继续（等价执行路径）
- **WHEN** 一次非流式请求的回答文本中只命中手机号或身份证号码、未命中禁词
- **THEN** 状态 200，`choices[0].message.content` 为脱敏后的文本（手机号换为 `[PHONE]`、身份证号换为 `[IDCARD]`），`choices[0].finish_reason` 等于 `stop`，响应头 `X-Gateway-Filter` 以 `pii:` 开头且不含 `blocked_output:`；该路径与流式路径对同一段文本给出相同的判定语义（脱敏后继续，而非中断）

#### Scenario: 流结束后残留的尾巴
- **WHEN** 上游流结束时判定器中仍留有未下发的尾部，且该尾部不是禁词前缀
- **THEN** 该尾部在 `finish_reason` 帧之前被完整下发，收流审计记录的实际发出文本包含这段尾部

### Requirement: 错误响应统一形状

所有端点的客户端可感知失败 **MUST** 返回标准错误对象，且状态码语义 **MUST** 保持不变。

#### Scenario: 输入命中禁词
- **WHEN** 请求消息体命中禁词
- **THEN** 状态 400，响应体为 `{"error":{"message","type":"invalid_request_error","code":"content_filtered_input","param"}}`，`message` 含命中词；上游未收到任何请求；审计记录一条 `status=400` 且 `filter_verdict` 以 `blocked_input:` 开头

#### Scenario: 参数越界属校验失败而非拦截
- **WHEN** 请求的 `max_tokens` 超出允许范围
- **THEN** 状态 400，`type` 为 `invalid_request_error`、`code` 为 `invalid_request`，`param` 等于 `max_tokens`，`code` 不等于 `content_filtered_input`

#### Scenario: 权限不足与未认证分流
- **WHEN** 请求携带无 `infer:write` 权限的合法令牌
- **THEN** 状态 403，`type` 为 `permission_error`、`code` 为 `permission_denied`；**WHEN** 请求完全没有令牌，**THEN** 状态 401，`type` 为 `authentication_error`、`code` 为 `unauthorized`

#### Scenario: 次数额度超额
- **WHEN** 该主体在该端点的窗口内调用次数达到上限
- **THEN** 状态 429，`type` 为 `rate_limit_error`、`code` 为 `rate_limit_exceeded`，响应头含 `Retry-After` 正整数秒与六项额度头；上游未收到请求

#### Scenario: 用量额度超额
- **WHEN** 次数未超额而用量额度已被占满
- **THEN** 状态 429，`type` 为 `rate_limit_error`、`code` 为 `token_quota_exceeded`，与次数超额共用同一错误体形状

#### Scenario: 上游异常
- **WHEN** 上游非流式调用失败或流式首帧预取失败
- **THEN** 状态 502，`type` 为 `server_error`、`code` 为 `upstream_error`；流式路径此情形下不得发出任何 `data:` 帧

#### Scenario: 审计不可用且字节尚未发出
- **WHEN** 非流式请求的审计写入失败，或流式请求的开流审计写入失败
- **THEN** 状态 503，`type` 为 `server_error`、`code` 为 `audit_unavailable`；两条路径都不产生任何业务响应字节（流式一帧都未下发）

#### Scenario: 审计失败但字节已发出（合法反例）
- **WHEN** 流式响应已经开始下发，收流审计写入失败
- **THEN** 已发出的内容不回滚、状态码不变，末帧 `finish_reason` 为 `error`（不引入任何非标准字段，否则帧形状就破了）；客户端仍收到终止帧与 `data: [DONE]`

### Requirement: 流式审计可串接

流式请求的两行审计 **MUST** 能按 `request_id` 串成同一次请求；断流 **MUST** 有补偿记录。

#### Scenario: 正常流式的两行审计
- **WHEN** 一次流式请求正常走完（含被内容过滤中断的情形）
- **THEN** 审计中出现两行：首行 `action="chat.stream.open"`、`filter_verdict="stream:open"`；次行 `action="chat.stream.close"`、`filter_verdict` 为 `clean` 或以 `blocked_output:` 开头；两行 `request_id` 相同且以 `stream-` 开头；次行 `status` 等于 200

#### Scenario: 首帧预取失败要补记
- **WHEN** 开流审计已写入，随后上游首帧预取失败
- **THEN** 状态 502，且审计中补记一行收口（`status=502`、`filter_verdict` 含 `stream:upstream_error`），不出现只有 `open` 没有收口的孤儿行

#### Scenario: 客户端断连
- **WHEN** 客户端在流结束前断开连接
- **THEN** 审计中补记收口行 `status=499`、`filter_verdict` 含 `stream:aborted`；该场景不产生面向客户端的错误响应

### Requirement: 请求侧承诺子集

端点 **MUST** 只承诺明确列出的请求参数；其余字段 **MUST** 被静默忽略，且 **MUST NOT** 透传上游。

#### Scenario: 未知字段被忽略
- **WHEN** 请求体携带 `user` 或 `top_p` 等未列入承诺范围的字段
- **THEN** 请求正常处理（不被 400 拒绝），且上游收到的请求载荷中不含该字段

#### Scenario: 承诺字段确实生效
- **WHEN** 请求体携带 `max_tokens` / `temperature` / `stream` / `stream_options`
- **THEN** 上游收到的载荷中这四个字段的值与请求一致（`stream` 与 `stream_options.include_usage` 在流式时出现）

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

### Requirement: 跨接口业务链路（流式违规到审计验链）

一次触发内容过滤的流式请求 **MUST** 能在审计查询与验链接口上得到一致、可核对的结论。

#### Scenario: 违规流式请求的完整链路
- **WHEN** 客户端以 `stream=true` 提交一段会命中禁词的请求并读到 `data: [DONE]`，随后用同一凭据依次查询 `GET /v1/audit` 与 `GET /v1/audit/verify`
- **THEN** 审计查询的 `items` 中最新两行满足：`action` 分别为 `chat.stream.open` 与 `chat.stream.close`、`request_id` 相同且以 `stream-` 开头、次行 `filter_verdict` 以 `blocked_output:` 开头并含命中词、次行 `status` 等于 200、两行 `model` 等于本次请求的模型名；验链响应 `ok` 为 `true`、`checked` 不小于本次查询到的条目数、`first_bad_index` 与 `first_bad_id` 为 `null`、`reason` 与 `message` 为空字符串或 `null`

### Requirement: 响应字段归属声明

契约字段的归属端点 **MUST** 与下方「字段归属表」逐行一致；该端点没有列表/详情之分，归属一律表述为「仅该端点（两形态）」。界面影响：无 —— 本仓无前端工程，变更只涉及后端响应结构与错误结构。

#### Scenario: 字段归属表逐行核对
- **WHEN** 评审人或测试逐字段核对契约字段的归属
- **THEN** 下表每行的「归属端点」列与 `proposal.md`「契约变更点」的同名字段一致，且不存在只在本端点一种形态出现的字段：

| 字段 | 归属端点 | 理由 |
|---|---|---|
| `choices`（含 `message.content` / `delta.content` / `finish_reason`） | 仅 `POST /v1/chat/completions`，两形态同一形状 | 两形态必须同形，否则客户端要写两套解析 |
| `usage`（三字段） | 仅 `POST /v1/chat/completions`（非流式全量、流式末帧） | 结算与观测需要，末帧一次即可 |
| `X-Gateway-Route` / `X-Gateway-Filter` / `X-Gateway-Audit-Id` | 仅 `POST /v1/chat/completions`，两形态走响应头；流式下过滤头为 `streaming` 占位、审计号指向开流行 | 网关旁证进业务体会破坏标准形状 |
| `X-Gateway-Route-Reason` | 仅 `POST /v1/chat/completions`，两形态走响应头（UTF-8 percent-encoded） | 「为什么走这个端点」属于诊断信息，进响应体会破坏标准形状；降级时理由被改写，客户端可据此发现配置没生效 |
| `error.type` / `error.code` / `error.param` | 全端点（错误响应） | 客户端按 `type` 分流、运维按 `code` 定位；`param` 仅参数错误出现 |

### Requirement: 路由理由随响应头下发

推理响应 **MUST** 始终下发 `X-Gateway-Route-Reason`，值为本次路由判定的中文理由，并按 UTF-8 percent-encoding 传输；**MUST NOT** 把该理由放进响应体。

#### Scenario: 常规路由也下发理由
- **WHEN** 客户端调用 `POST /v1/chat/completions`，路由判定为常规 awq 路径
- **THEN** 响应头含 `X-Gateway-Route-Reason`，解码后为常规路径的判据原文

#### Scenario: 降级时理由含降级说明
- **WHEN** 路由判定为 bf16 但 bf16 上游未配置
- **THEN** `X-Gateway-Route-Reason` 解码后同时含原判据与「已降级回 awq」

#### Scenario: 响应体不含理由字段
- **WHEN** 客户端检查任意一次推理响应的响应体
- **THEN** 顶层键中不含 `route` / `route_reason`，理由只出现在响应头
