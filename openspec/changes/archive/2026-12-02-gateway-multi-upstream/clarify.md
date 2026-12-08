## Decisions（决策结论）

| # | 决策 | 备选与否决理由 | 约束 / 后果 |
| --- | --- | --- | --- |
| D74 | 上游按端点注册表选址：网关持有 `{awq, bf16}` 两组上游，路由结果直接索引 | B「单上游带 endpoint 参数」要改 `Upstream` 协议，所有测试替身跟着改；C「按 model 名猜地址」把地址规则散在字符串比较里，接第三个上游就烂 | 注册表缺哪个端点，就走 D75 的降级 |
| D75 | 只配了 `VLLM_BASE_URL` 而路由判定要 bf16 时：运行期降级回 awq，并在理由里标明，不启动失败 | A「启动即失败」把单实例本地运行的演示门槛抬高；C「返回 502」把一次配置缺失变成用户可见故障 | 降级必须可见（D78），否则等于静默错路由 |
| D76 | 本轮不做故障切换：选中的上游 5xx / 超时仍返回 502 `upstream_error` | B「awq→bf16 单向重试」要一并定清重试计费、额度退补、审计行数与流式已发字节；C「双向互备」会把双卡 TP=2 的 BF16 当高频兜底，违背 B5「宁可慢不要错」 | 错误信息必须带目标地址，省掉排查时的猜 |
| D77 | 回退阈值读 `FALLBACK_TOKEN_THRESHOLD`，缺省 8192 | 决策 B5 原文「阈值默认 8192，来自 `.env` 的 `FALLBACK_TOKEN_THRESHOLD`，不得硬编码」，现状 `gateway/main.py:58` 是硬编码 | 非法值回落默认并告警，不静默 |
| D78 | 新增响应头 `X-Gateway-Route-Reason`，始终下发，中文按 UTF-8 percent-encoding | B「头里只放短码 + 理由进台账新列」要动台账列（进哈希、改建表、写迁移）；C「只进日志」让「为何没按规则走 bf16」客户端无感知 | 复用 `X-Gateway-Filter` 的现成编码机制 |
| D79 | 不做按比例灰度 | B5 已把回退条件定成两个确定性判据；掺入百分比会让「为什么这单走了 bf16」不可解释 | 灰度留到有双实例真实流量后另开 |
| D80 | 不探活：启动时不打 `/health`，首次真实调用失败即 502 | B「启动探一次」让启动依赖网络，且测试要注入探针 | 错误信息带地址即可定位 |
| D81 | 地址来源：awq = `VLLM_BASE_URL`、bf16 = `BF16_BASE_URL` | 两者在 `.env.example:33-34` 已声明 | 现状两个 env 均零引用，本 change 一并接上 |
| D82 | `build_server` 保留 `upstream=` 作为默认上游，另加 `upstreams=` 字典按端点覆盖 | B「只留字典」要改 5 个调用点与 20 多处断言；C「替身自动兼任两端点」让「真选了 bf16」与「降级到 awq」在测试里无法区分 | 4 个测试 fixture 与快照生成器零改动 |
| D83 | 测试用两台独立假上游，按端点注入 | 单实例按 model 分派无法证明「请求真的换了机器」 | 演示同一口径 |
| D84 | 理由头始终下发（含常规 awq 路由） | 与 `X-Gateway-Filter` 的 `clean` 也始终下发同一取向；「仅降级时发」会让客户端要处理两种形态 | 快照 9 场景全部新增该头 |

### 说明：D81 / D83 / D84 为推论

D81 由 D74 直接推出（注册表要有地址来源）；D83 由「证明请求真的换了机器」这一验收目标推出；D84 由既有过滤头的发放习惯推出。三者都是「确定后不会返工」的项，未单独占提问额度。

### 问题与意图

`X-Gateway-Route` 从契约落地那天起就在撒谎：路由判定 `bf16`，请求却始终发往 `VLLM_BASE_URL`。要让这个头变成可信的证据，必须让路由结果真正决定请求去哪台机器。

### 范围与边界

- 做：上游注册表与按端点选址、bf16 缺配置时的降级与标明、阈值读配置、理由头、失败文案带地址、两台假上游的演示。
- 不做：跨上游重试 / 熔断、按比例灰度、启动探活、新错误码（`upstream_error` 已够用）。

### 落位

- `gateway/router/fallback.py`：`RouterPolicy` 由外部传入阈值（已有字段，只改调用方）。
- `gateway/contract.py`：新增 `HEADER_ROUTE_REASON` 常量与 `headers(route_reason=...)`。
- `gateway/main.py`：`Server.upstreams`、`build_server` 装配、`_Prepared` 增 `endpoint` 与 `route_reason`、两形态按端点取上游、502 文案带地址。

### 接口细节

- 理由头的值直接取 `RouteDecision.reason`（中文原句），降级时拼成 `bf16 未配置，已降级回 awq（<原句>）`。
- `X-Gateway-Route` 的值是**实际**命中的端点（降级时为 `awq`），与理由头自洽。
- 502 的 message 形如 `上游 awq 不可用（http://127.0.0.1:8000）：ConnectError`。

### 质量门

`compileall`、`pytest`、`scripts/verify.sh`、`scripts/demo.sh`；新增三条断言（bf16 选址、降级理由、阈值来自配置）。

### 关联面

见下方 Related-Surface Survey。

## Users & Scenarios（用户与场景）

- 演示观看者：想看「结构化请求真的打到 BF16 实例」的可见证据。
- 接入方开发者：想从响应头判断自己这次请求走的是哪台机器、为什么。
- 值守工程师：上游报错时想知道网关打的是哪个地址。

## Related-Surface Survey（关联场景清点）

| 消费者 | 位置 | 现状 | 本 change 影响 |
| --- | --- | --- | --- |
| 路由决策 | `gateway/router/fallback.py:52-64` | `plan()` 产出 `use_bf16` 与 `reason`，`reason` 无人读取 | 阈值来源改配置；`reason` 首次被消费 |
| 上游构造 | `gateway/main.py:230` | `upstream or HttpxUpstream(_upstream_base_url())`，单实例 | 改为注册表 + 默认上游 |
| 模型名选择 | `gateway/main.py:508` | 按 `decision.use_bf16` 选 `model_bf16`/`model_awq` | 保持；与端点同源 |
| 非流式调用 | `gateway/main.py:~470` | `srv.upstream.chat(payload)` | 改按端点索引 |
| 流式调用 | `gateway/main.py:~660` | `getattr(srv.upstream, "stream_chat", None)` | 改按端点索引，能力探测留在实例上 |
| 响应头 | `gateway/contract.py:headers()` | 三元组 + 六额度头 | 增 `X-Gateway-Route-Reason` |
| 契约快照 | `tests/fixtures/contract_snapshot.json` | 9 场景、7 个关注头 | 全部新增理由头后重生成 |
| 假上游 | `tools/fake_upstream.py` | 单实例、不暴露身份 | 加 `FAKE_NAME`，响应带 `served_by` |
| 演示编排 | `scripts/demo.sh` | 起一台 fake(8100) | 起两台（8100 awq / 8101 bf16） |
| 文档 | `docs/00-decisions.md` 等三份 | 无上游选址说明 | E14 + 缺口 + 合规节 |

## 字段归属结论（Field Placement）

| 事实 | 归属面 | 理由 |
| --- | --- | --- |
| 实际命中的端点（awq/bf16） | 响应头 `X-Gateway-Route` | 已是既有契约，客户端要判断这次连的是哪台 |
| 为什么走这条 | 响应头 `X-Gateway-Route-Reason` | 客户端可见，与过滤头同层；不塞进标准响应体 |
| 上游地址 | 错误 message（仅失败时） | 正常响应不需要暴露拓扑 |
| 路由细节（阈值命中、条件命中） | 理由头 + 台账 `model` 字段 | 理由头给人看，台账留证 |

## Architecture Direction

用户确认：m01530 方案摘要发出后，用户（m01531）回「通过」。此前 7 条决策（D74–D76、D78、D80、D82 及两条演示相关）均由用户在 `ask_user_question` 中逐项选定。

## Authoring Tier

完整提案：clarify + proposal + spec + design + tasks + prototype。

## 执行边界

```yaml
task_groups:
  - id: G1
    name: 路由选址与降级
    paths: [gateway/, tests/]
  - id: G2
    name: 全链一致（演示、文档、校验）
    paths: [gateway/, tests/, tools/, scripts/, docs/, .env.example]
```

## Initial Capabilities

`gateway-upstream-routing`（新增）、`gateway-chat-contract`（追加需求）。
