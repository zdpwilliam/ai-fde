> **前置 change：** 无。本 change 是 `openspec/changes/` 下的首个 change，无上游依赖。
>
> **状态：** 2026-12-02 全部完成。证据：`pytest` 279 项全绿（8.7s）、`scripts/verify.sh` 八段全过（含契约快照与文档一致两项新门槛）、`scripts/demo.sh` 八场景全过。实现期两处口径细化已回写 spec / proposal / design / clarify。

## 1. 契约零件与形状快照

<!-- 交付价值：形状拼装从路由函数里被剥离出来，成为一个可以脱离服务单测、可以逐字段比对的纯部件。
     组内顺序：新建部件 → 单测 → 快照数据 → 快照比对 → 质量门。 -->

- [x] 1.1 新建契约模块 `gateway/contract.py`：集中承载非流式成功形状（`choices[0].message.content`）、流式 chunk 帧形状（`choices[0].delta.content` + 末帧 `finish_reason` 与 `usage`）、标准错误体拼装、三个响应头（`X-Gateway-Route` / `X-Gateway-Filter` / `X-Gateway-Audit-Id`）、错误来源到 `type`/`code` 的映射表；模块内不读环境变量、不碰网络、不写磁盘 [spec:gateway-chat-contract#非流式响应形状]
- [x] 1.2 新建 `tests/test_contract.py`：逐条断言两种成功形状、四类错误来源的映射结果（含 `param` 只在参数错误时出现）、响应头三个键名与取值格式、审计接口成功形状原样透出（字段未被重命名） [spec:gateway-chat-contract#错误响应统一形状]
- [x] 1.3 新建 `tests/fixtures/contract_snapshot.json`：覆盖 8 个场景（正常问答、PII 脱敏、输入拦截、输出替换、结构化路由、越权、流式正常、流式中断）的字段指纹，只记字段名、类型与嵌套深度，不记文案与随机 id [spec:gateway-chat-contract#非流式响应形状]
- [x] 1.4 新建 `tests/test_contract_snapshot.py`：逐场景比对产出与快照，差异按字段路径报出；另加两条反向断言 —— 非流式响应顶层不得出现 `content`/`route`/`route_reason`/`filter`/`audit_id`，流式帧顶层不得出现 `route`/`route_reason`/`filter`/`audit_id` 且 `choices[0]` 内不得出现 `content` [spec:gateway-chat-contract#流式响应形状]
- [x] 1.5 质量门：`compileall` 通过 + 全量 `pytest` 绿（含既有 239 项与新用例），单测总时长不超过 15s [infra]

## 2. 网关切换与全链一致性

<!-- 交付价值：线上两个形态真正换成标准形状，项目内所有消费方与文档同步，形状与文档漂移从此可被机器拦住。
     组内顺序：网关接线 → 两个测试文件断言 → 演示脚本 → 文档 → 验证脚本 → 质量门。 -->

- [x] 2.1 改造 `gateway/main.py`：非流式与流式都改走契约层拼装，网关旁证写响应头并从响应体/帧中移除；四类错误来源（输入拦截 / 参数越界 / 权限与未认证 / 上游异常 / 审计不可用）统一走标准错误体且状态码语义不变；保持流式语义 —— 开流审计先落库失败即 503 且未发任何帧、收流写第二行同 `request_id`、断连补记 499、命中过滤末帧 `finish_reason=content_filter`、已发字节后审计失败降级为末帧 `finish_reason=error`（不引入非标准字段） [spec:gateway-chat-contract#流式审计可串接]
- [x] 2.2 改写 `tests/test_gateway.py` 中两处形状断言（`:130` 与 `:208`）：改读 `choices[0].message.content`；补一条断言「响应体顶层不含 `content`」与一条「三件套响应头存在」 [spec:gateway-chat-contract#非流式响应形状]
- [x] 2.3 改写 `tests/test_gateway_stream.py` 中 `:160` 的断言以适配帧字段收敛，并补「帧内不含网关旁证」的反向断言；保留既有 16 项语义用例不改语义（尤其第 37 字与跨增量拆分两例） [spec:gateway-chat-contract#违规内容不得越过用户视野]
- [x] 2.4 改造 `tools/demo_flow.py`：删除兼容两形状的读取层，只按标准形状读；八个场景的断言与打印随之调整（含场景 7 的「前 36 字 + 标记」校验） [spec:gateway-chat-contract#违规内容不得越过用户视野]
- [x] 2.5 同步三份文档：`docs/00-decisions.md` 新增 `E10：对外契约以 OpenAI 为准` 与变更记录行；`docs/README.md` 缺口第 6 条销账并补两条（收流审计是补偿性的、端点双形态故不再声明响应模型）；`docs/02-compliance-lab.md` 补「契约形状与流式审计语义的对应关系」 [infra]
- [x] 2.6 改造 `scripts/verify.sh`：增加契约快照一致性检查（快照与代码产出字段集一致）与文档一致性检查（`docs/README.md` 已知缺口为连续编号有序列表且条目数匹配脚本内常量；`docs/00-decisions.md` 存在 `E10` 行且变更记录含本次日期） [infra]
- [x] 2.7 质量门：`scripts/verify.sh` 通过 + `scripts/demo.sh` 八场景全过 + 全量 `pytest` 绿 + 流式路径无新增等待（单测总时长 ≤15s） [infra]
