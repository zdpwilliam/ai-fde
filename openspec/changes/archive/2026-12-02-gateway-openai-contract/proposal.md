## Why

这套网关已经能跑完整条职责链（认证 → 授权 → 输入过滤 → 路由 → 上游推理 → 输出过滤 → 审计 → 返回），流式过滤也已能精确到「违规词出现在第 37 个字时只放行前 36 个」的程度。但它对外承诺的形状仍是非标准的：非流式返回自定义 `{"content": ...}`，流式帧里混着 `route` / `filter` / `audit_id`，错误响应自成一套。结果是三个具体损失：

1. **可替换性为零**：任何标准 OpenAI 客户端（SDK、curl、第三方工具、评测框架）都要写一层适配才能用，而这层适配一旦写错，演示现场表现为「解析失败」而不是「策略生效」。
2. **形状漂移无人拦**：`docs/README.md` 的已知缺口第 6 条挂了很久 —— 文档写着「网关返回自定义形状」，代码就一直是自定义形状，没有机制在合入前拦住这种「文档记账、代码不还」的循环。
3. **项目方案没有单一入口**：架构、部署、审计、合规、容量、演进六件事散落在 `docs/` 六份文档与 `bench/`、`analysis/` 的 README 里，评委或新接手的工程师要读六处才能拼出全貌，且任一处与代码不一致都没人发现。

同时流式这条路径上有一批只在口碑里存在的语义：开流审计先落库失败即 503、收流两行同 `request_id`、断流补记 `status=499`、命中后 `finish_reason=content_filter`。这些语义目前只由 `tests/test_gateway_stream.py` 的 16 个用例守着，没有进 spec —— 重构时守住它们靠的是运气。

本次要做的是两件事的合并：**把对外形状换成标准**，**把整仓系统方案定稿成可评审的单一入口**。

## What Changes

1. **非流式响应改形状**：`choices[0].message.content` 取代顶层 `content`，`id` / `object` / `created` / `model` 齐备。
2. **流式帧收敛**：每帧只留 `id` / `object` / `model` / `choices[0].delta` / `finish_reason`，末帧带 `usage`；`route` / `filter` / `audit_id` 从帧里移出。
3. **网关旁证走响应头**：`X-Gateway-Route`、`X-Gateway-Filter`、`X-Gateway-Audit-Id` 三个头覆盖两种形态。
4. **错误体统一**：四类来源（输入拦截 / 校验失败 / 权限不足 / 上游异常 / 审计不可用）映射为标准错误对象；`type` 走标准枚举，`code` 用自有短码。
5. **契约层独立成模块**：成功拼装、错误体、响应头集中一处，路由函数只做编排。
6. **请求侧承诺子集**：明确接受 `model` / `messages` / `max_tokens` / `temperature` / `stream` / `stream_options`，其余静默忽略、不透传。
7. **用量口径写明**：`usage.prompt_tokens` 标注为估算值，`tests` 与文档同口径。
8. **审计接口纳入契约规范**：`GET /v1/audit` 与 `GET /v1/audit/verify` 形状冻结（不跟随 OpenAI 标准），错误体归属统一错误层。
9. **契约快照与反向断言**：8 个场景的响应字段指纹入快照，另加反向断言「响应体不得出现顶层 `content`」。
10. **质量门加固**：`scripts/verify.sh` 增加契约快照一致性与文档一致性两项检查。

## Related Surface（关联场景）

| # | 位置 | 事实 | 裁定 |
|---|---|---|---|
| 1 | `gateway/main.py:304` `POST /v1/chat/completions` | 双形态同路径 | **纳入**（形状变更主体） |
| 2 | `gateway/main.py:690` `GET /v1/audit` | 自有分页形状 | **纳入**（冻结字段与错误体） |
| 3 | `gateway/main.py:700` `GET /v1/audit/verify` | 六字段验链结论 | **纳入**（同上） |
| 4 | `gateway/main.py:262` / `:273` | 令牌与模型清单 | **排除**：成功体不属本次范围（D3），错误体经统一错误层自动获得标准形状 |
| 5 | `gateway/main.py:719` `_extract_content` | 读**上游**标准形状 | **排除**：方向相反，本次改网关出口 |
| 6 | `gateway/filter/stream.py` `StreamGuard` | 逐 delta + 前缀保留 + 句末 flush | **排除**：行为不变，已有 16 项用例覆盖 |
| 7 | `tools/demo_flow.py:88-93` / `:173` | 兼容两形状的读取层 | **纳入**：删旧分支，避免兼容层掩盖漂移 |
| 8 | `tests/test_gateway.py:130` / `:208` | 断言 `["content"]` | **纳入**：必改 |
| 9 | `tests/test_gateway_stream.py:160` | 断言累计文本 | **纳入**：需同步 |
| 10 | `bench/client/stream.py:58-61` | 已按标准形状解析 | **排除**：改动零收益 |
| 11 | `tools/fake_upstream.py:101` | 上游模拟器，输出标准形状 | **排除**：与网关出口无关 |
| 12 | `docs/README.md` 缺口 6 / `docs/02-compliance-lab.md` §4.3 / `docs/00-decisions.md` | 文档记账 | **纳入**：销账、补两条、新增 E10 |

共享逻辑：**响应拼装**原先散落在路由函数内，被两个形态共同消费；按规则须在同一 change 内一并适配，故非流式与流式不容许拆成两个 change。

## 契约变更点（Contract Changes）

**DDL：不涉及。** 理由：`audit_log` 表的列结构（含 `prev_hash` / `row_hash`）本次不动，流式两行审计复用现有列（`action` 区分 `chat.stream.open` / `chat.stream.close`，`request_id` 串起同一次请求，`filter_verdict` 承载 `stream:open` / `blocked_output:*` / `stream:aborted`）。若有人在实施中「顺手加列」，按 is-not-in-scope 处理。

| 端点（方法 + 路径） | 请求/响应结构变化 | 新增/修改 | 兼容性影响 |
|---|---|---|---|
| `POST /v1/chat/completions`（非流式） | 响应体：`{id, object:"chat.completion", created, model, choices:[{index, message:{role, content}, finish_reason}], usage:{prompt_tokens, completion_tokens, total_tokens}}`；移除顶层 `content` / `route` / `route_reason` / `filter` / `audit_id` | 修改 | 破坏性：读顶层 `content` 的脚本会断；项目内消费方 3 处已在同一 change 适配 |
| `POST /v1/chat/completions`（流式） | 响应体：`data:` 帧 `{id, object:"chat.completion.chunk", created, model, choices:[{index, delta:{content}, finish_reason}]}`，末帧带 `usage`，随后 `data: [DONE]`；移除帧内 `route` / `route_reason` / `filter` / `audit_id` | 修改 | 破坏性同上；已按标准解析的 `bench` 不受影响 |
| `POST /v1/chat/completions`（两形态响应头） | 新增 `X-Gateway-Route`（`awq` / `bf16`）、`X-Gateway-Filter`（`clean` / 判定串；流式为 `streaming` 占位）、`X-Gateway-Audit-Id`（整数） | 新增 | 非破坏性：未识别的头被客户端忽略 |
| 全部端点（错误响应） | `{"error": {"message", "type", "code", "param"}}`；`type` ∈ `invalid_request_error` / `authentication_error` / `permission_error` / `rate_limit_error` / `server_error`；`code` ∈ `content_filtered_input` / `audit_unavailable` / `upstream_error` / `invalid_request` / `permission_denied` / `unauthorized` | 修改 | 破坏性：读 `detail` 的客户端需改读 `error.message`；项目内无此消费者 |
| `GET /v1/audit` | 形状不变：`{items, total, limit, offset, chain}`；错误体归属统一错误层 | 修改（仅错误体） | 非破坏性 |
| `GET /v1/audit/verify` | 形状不变：`{ok, checked, first_bad_index, first_bad_id, reason, message}`；错误体同上 | 修改（仅错误体） | 非破坏性 |

**请求侧承诺**：接受 `model`、`messages`、`max_tokens`（1..4096）、`temperature`、`stream`、`stream_options`；其余字段（含 `user`、`top_p`、`stop`）静默忽略且不透传上游。理由：严格 400 会把标准客户端常规字段打成硬失败，透传则替上游背未测过的契约。

**用量口径**：`prompt_tokens` 为字符长度估算（`len(prompt_text)`），`completion_tokens` 优先取上游 `usage`、缺省按内容长度估算。spec 与文档同口径写明「估算值」。

响应字段归属（逐字段）：

| 字段 | 归属端点（仅列表/仅详情/两者） | 理由 | 若两者：必要性与 payload 成本 |
|---|---|---|---|
| `choices` | 仅 `POST /v1/chat/completions`，两形态同形 | 端点无列表/详情之分，两形态必须同形，否则客户端写两套解析 | 必要性：可替换性本身；成本：非流式一层嵌套，流式每帧 5 键 |
| `usage` | 仅 `POST /v1/chat/completions`（非流式全量、流式末帧） | 结算与观测需要 | 必要性：计费口径；成本：末帧一次 |
| `X-Gateway-Route` / `X-Gateway-Filter` / `X-Gateway-Audit-Id` | 仅 `POST /v1/chat/completions`，两形态走响应头 | 网关旁证进业务体会破坏标准形状 | 必要性：演示与排障；成本：三个头，无实体开销 |
| `error.type` / `error.code` | 全端点（错误响应） | 客户端按 `type` 分流、运维按 `code` 定位 | 必要性：可编程错误处理 |
| `items` / `total` / `limit` / `offset` / `chain` | 仅 `GET /v1/audit` | 分页与验链摘要的复合响应 | 必要性：审计前端与脚本依赖 |
| `ok` / `checked` / `first_bad_index` / `first_bad_id` / `reason` / `message` | 仅 `GET /v1/audit/verify` | 项目独有的验链结论 | 必要性：合规交付物 |

## Implementation Outline（实施逻辑）

1. **先保命**：把 `gateway/`、`tests/`、`tools/` 三个目录整目录复制到 `.rollback/<时间戳>/`，回滚即为整目录还原（本仓不是 git 仓库）。
2. **立契约层**：新建一个只做拼装的模块，管三件事 —— 成功的两种形态怎么拼、错误响应怎么拼、三个响应头带什么；它不读环境变量、不碰网络、不写磁盘，输入输出都是纯数据。
3. **拼装规则落定**：非流式把回答文本放进 `choices[0].message.content`，流式把增量放进 `choices[0].delta.content`，末帧补 `finish_reason` 与用量；错误按「来源 → 标准类型 + 自有短码」的表映射，`param` 只在参数错误时填字段名。
4. **接线非流式**：路由函数拿到上游回答后交给契约层拼装，把路由去向、过滤判定、审计编号写进响应头，不再写进响应体。
5. **接线流式**：开流前先用同一 `request_id` 写一行开流审计，写不进就以 503 终止（此时一帧都还没发出）；随后预取上游第一帧，失败则 502 并把开流那行补记为失败；正常路径逐帧判定、逐帧下发，命中过滤时末帧 `finish_reason` 置为 `content_filter` 且只发一枚标记；收口时写第二行审计，记下状态码、实际发出的文本与两行的 `request_id` 相同。
6. **消费方适配**：演示脚本删掉「兼容两形状」的读取层，改为只读标准形状；两处既有断言同步改写；压测客户端与上游模拟器不动（已符合标准）。
7. **锁住契约**：把 8 个场景的响应字段指纹（字段名、类型、嵌套深度）写进快照文件，加一个逐字段比对的测试；再加反向断言 —— 非流式与流式响应体里都不得出现顶层 `content`。
8. **质量门**：验证脚本增加两项 —— 契约快照与代码产出字段集一致、文档口径与代码一致（README 已知缺口为有序列表并条目数匹配常量；决策台账存在 `E10` 行且变更记录含本次日期）。
9. **文档收尾**：决策台账新增 `E10` 与变更记录行；README 缺口第 6 条销账并补两条新缺口（收流审计是补偿性的、端点双形态不再声明响应模型）；合规文档补「契约形状与流式审计语义的对应关系」。
10. **回归验证**：全量测试、验证脚本、演示脚本三条命令都要绿，演示里第 37 个字的中断必须肉眼可见。

## Rule Boundary（规则边界）

| 规则 | 该拦的条件 | 该放的例外与合法反例（附应有处理） | 判定挂载点 |
|---|---|---|---|
| 错误来源到标准类型的映射 | 请求确实带四类失败之一：输入命中禁词或 PII 归一化后仍越界、令牌缺失或无权限、上游连接/状态异常、审计写入失败 | ① 请求参数越界（`max_tokens` 超范围）属**校验失败**而非拦截，应映射 `invalid_request_error` / `invalid_request` + `param` 指明字段；② 流式**已发出字节后**才发生审计写入失败：不拦、不回 503，改为末帧带 `filter_note=audit_failed`，因为字节已不可撤回；③ 客户端主动断连（499）不视为错误，只补记审计行 | 挂载在「响应拼装」这一动作上：所有客户端可感知的失败都必须经过同一个拼装出口，任何绕过出口直接抛裸 `HTTPException` 的路径都视为缺陷 |
| 过滤命中与 `finish_reason` 的对应 | 流式判定结果为 `flagged`（禁词命中） | ① 仅 PII 命中（`changed` 但未 `flagged`）不是中断，应脱敏后继续，末帧 `finish_reason` 仍为 `stop`；② 禁词命中的同时上游报错：优先标 `error`，因为错误诊断价值高于内容判定；③ 终止标记后上游仍有剩余帧：**直接丢弃**，不再发送任何内容帧 | 挂载在「流式判定」这一动作上，与输入侧拦截共用同一套判定结果语义（`flagged` / `changed` / `clean`） |
| 开流审计的先写后发 | 流式请求在发出任何字节之前，开流审计行写入失败 | ① 上游在预取阶段就失败（502）：开流行已写入，必须补记失败状态，不得留下「打开了却没收口」的孤儿行；② 端点未实现流式能力（上游对象无流式方法）：属于能力缺失，回 502 且不写开流行，因为请求根本没有进入流式状态 | 挂载在「发起流式响应」这一动作上：先落库、再发首帧的顺序不可交换 |

**等价执行路径**

| 意图 | 路径 | 检查是否正确触发 |
|---|---|---|
| 「这条请求该不该拦」 | 非流式：整段文本一次性判定 | 触发（输入侧 400 / 输出侧替换为拦截文案） |
| 同上 | 流式：逐增量判定 + 前缀保留 + 句末 flush | 触发（只放行干净前缀 + 标记 + `content_filter`） |
| 「失败要可编程处理」 | 非流式错误：路由层抛错 → 统一错误层 | 触发（四类来源同一形状） |
| 同上 | 流式错误：预取失败 502 / 中途失败末帧 `finish_reason=error` | 触发（两种形态各有一处断点，均已覆盖） |
| 「审计要能串起来」 | 非流式：一行审计，`request_id` 即返回体 `audit_id` 对应行 | 触发（既有用例覆盖） |
| 同上 | 流式：开流行 + 收流行为同一 `request_id` | 触发（新增用例覆盖，见 spec） |

## Capabilities

### New Capabilities

- `gateway-chat-contract`: chat completions 的对外形状（非流式与流式同形）、网关旁证走响应头、四类错误的统一错误体、请求侧承诺子集、用量估算口径。
- `gateway-audit-api`: 审计查询与验链的字段冻结与错误体归属（形状不跟随 OpenAI 标准，理由见 design）。

### Modified Capabilities

（无：`openspec/specs/` 目前为空，本次两个能力均为新建。）

## Impact

**受影响代码**

| 文件 | 改动性质 |
|---|---|
| `gateway/contract.py` | 新建：成功拼装、错误体、响应头、错误映射表 |
| `gateway/main.py` | 修改：两形态接线、错误路径改走契约层、流式审计两行与响应头 |
| `tests/test_contract.py` | 新建：契约层单测 |
| `tests/test_contract_snapshot.py` | 新建：快照比对 + 反向断言 |
| `tests/fixtures/contract_snapshot.json` | 新建：8 场景字段指纹 |
| `tests/test_gateway.py` | 修改：`:130`、`:208` 断言改写 |
| `tests/test_gateway_stream.py` | 修改：`:160` 断言改写 |
| `tools/demo_flow.py` | 修改：删旧格式兼容分支 |
| `scripts/verify.sh` | 修改：加两项门槛 |
| `docs/00-decisions.md` / `docs/README.md` / `docs/02-compliance-lab.md` | 修改：台账 E10、缺口销账补两条、契约与审计对应关系 |

**不受影响**：`bench/client/stream.py`、`tools/fake_upstream.py`、`gateway/filter/*`（含 `StreamGuard` 语义）、`gateway/audit/store.py` 表结构、`gateway/router/*`。

**依赖**：零新增。**接口**：见上表，6 个端点的响应形状或错误体有变。**系统**：无新增服务、无新增中间件。

## 界面影响声明

**不涉及用户可见界面。** 理由：本仓无前端工程，网关对外只有 HTTP 接口与命令行演示脚本，本次变更只改响应结构与错误结构这两个后端可观察面；`design.md` 的「界面与实现映射」小节同口径记为不适用。

## 拆分边界

本仓单仓交付，无跨仓库改动。若日后前端需要接入审计看板，另提 change，并在其 proposal 内引用本 change 的 `gateway-audit-api` 字段冻结结论。
