## MODIFIED Requirements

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
