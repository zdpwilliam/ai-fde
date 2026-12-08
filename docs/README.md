# 双项目实验室

围绕两段技术描述各做一个可跑、可验证、可写进作品集的实践项目。共享同一套 Docker 编排与模型权重，
但**结论各自独立**：一个回答「这台机器能扛多少、每百万 token 多少钱」，一个回答「数据怎么证明没出门、出了事怎么查」。

| | 项目一 · 推理引擎调优 | 项目二 · 私有化与合规 |
|---|---|---|
| 核心问题 | A100 80G 上 32B AWQ 的最大稳定吞吐与单位成本 | 数据不出域 + 权限 + 审计 + 内容安全 + 备案节奏 |
| 主交付 | [实验手册](01-infer-engine-lab.md) | [方案书](02-compliance-lab.md) |
| 可跑的东西 | `bench/` + `analysis/` | `gateway/` |
| 判据 | 三档 SLA（TTFT/TPOT p95、违约率 <1%） | 篡改可检出、越权 403、审计 fail-closed |
| 当前状态 | 代码 630 项测试通过（开真库集成时 644 项），硬件数据待压测 | 网关全链路测试通过（含真 PG / 真 Redis 集成测试），合规材料待填 |

---

## 目录

```
bench/          压测：profiles（4 种负载）/ sla / client（SSE 流式）/ stage（阶梯）/ matrix（网格）/ run.py（CLI）
gateway/        网关：auth（JWT）/ rbac（4 角色）/ audit（哈希链）/ filter（双向+流式）/ router（AWQ↔BF16）
analysis/       成本模型（三口径 + MFU + 盈亏平衡）
deploy/         docker-compose（local 7B / cloud 32B；bf16 TP=2 见 compose.bf16.yml）、Prometheus、Grafana、PostgreSQL 建表
scripts/        up / smoke / kernel_check / bench / prefix / netcheck / anchor / verify / architecture / host_bootstrap.ps1
docs/           00-decisions（58 条台账）、01/02 手册、03-compliance、04-sop、05 追问、06 部署、07 方案书、08 实验报告、09 红队、10 架构设计、figures/、evidence/
openspec/       提案标准：config.yaml + schemas/spec-driven-standard + specs/（10 个 base spec）+ changes/（归档）
AGENTS.md       项目特化约束入口（技术栈 / 命令入口 / 质量门 / 平台坑位）——提 change 的子代理先读它
tests/          630 项（开真库集成 644 项）
```

---

## 快速开始

```bash
# 环境（Python 3.12 + .venv，见 docs/00-decisions.md 的 G1）
uv pip install --python .venv/Scripts/python.exe -r requirements.txt

# 自检（台账 / 目录 / 环境 / 一致性 / 语法 / 测试 / 交付物）
bash scripts/verify.sh

# 只演示合规链路，不需要 GPU
.venv/Scripts/python.exe -m uvicorn gateway.main:app --port 8080

# 起引擎（需 Docker daemon；本机已打通，compose 可真起 PG / Redis）
bash scripts/up.sh local
bash scripts/kernel_check.sh
bash scripts/bench.sh
```

### 真库集成测试（默认不跑）

```bash
# 起真库
docker compose -f deploy/docker-compose.yml up -d postgres redis

# 单测（默认）：永远跑在内存后端上，不会碰到这台机器上配了什么
.venv/Scripts/python.exe -m pytest tests -q

# 真库集成：显式开启 + 用专用变量名（AI_FDE_TEST_*）
AI_FDE_RUN_DB_INTEGRATION=1 \
AI_FDE_TEST_PG_DSN='postgresql://lab:labpass@127.0.0.1:5432/lab' \
AI_FDE_TEST_REDIS_URL='redis://127.0.0.1:6379/0' \
  .venv/Scripts/python.exe -m pytest tests -q
```

为什么要「专用变量名 + 显式开关」两重保险：`build_server()` 是**地址即开关**——
`PG_DSN` 非空就装真 PG 后端、`REDIS_URL` 非空就装真共享账本。部署时这正是我们要的，
但如果单测也看得见这两个变量，开发机上 export 过一次之后，单测就会静默连到真库
（断言「读内存后端的行」直接炸成 `AttributeError`），而真库集成测试又会因为同一个
变量以为自己在跑真库。所以 `tests/conftest.py` 把部署用的名字搬到 `AI_FDE_TEST_*`
再删掉；集成测试反过来要用专用名字，并且必须显式 `AI_FDE_RUN_DB_INTEGRATION=1`——
避免有人在一台装了生产 DSN 的机器上随手一跑 pytest 就连上去。

---

## 环境约定（踩过的坑，别重犯）

| 约定 | 原因 |
|---|---|
| 测试只用 `.venv`（3.12.13） | 系统 Python 3.14 上 pytest 插件不齐 |
| `pip` 换成 `uv pip` | 沙箱拒绝 pip 在临时目录解包（Errno 13） |
| 测试不要依赖 `tmp_path` 的默认实现 | 编号目录 + 锁文件被沙箱拒；已在 `tests/conftest.py` 用 `os.makedirs` 覆盖 |
| `--basetemp` 不要设 | 同上 |
| Makefile 只是转调 `scripts/*.sh` | 本机无 make，且避免两处各写一份逻辑 |

---

## 文档索引

| 文件 | 用途 | 状态 |
|---|---|---|
| [00-decisions.md](00-decisions.md) | 58 行决策台账（目标/硬约束/取舍/为什么） | 持续更新 |
| [01-infer-engine-lab.md](01-infer-engine-lab.md) | 项目一实验手册 | 骨架完成，**数据待压测填** |
| [02-compliance-lab.md](02-compliance-lab.md) | 项目二方案书 | 骨架完成 |
| [03-compliance/等保2.0-差距表.md](03-compliance/等保2.0-差距表.md) | 68 项差距与处置（A–G 七组） | 已完成 |
| [03-compliance/等保2.0-差距表.xlsx](03-compliance/等保2.0-差距表.xlsx) | 同一份差距表的 xlsx 投影（4 个 sheet，`tools/build_gap_table.py` 生成） | 已完成 |
| [03-compliance/算法与模型备案清单.md](03-compliance/算法与模型备案清单.md) | 备案材料、时间线、退回原因 | 已完成 |
| [04-sop/离线模型导入SOP.md](04-sop/离线模型导入SOP.md) | 不出域导入七步 + 断网验证 | 已完成 |
| [04-sop/fault-audit-down.md](04-sop/fault-audit-down.md) | 审计不可写的三级降级、fail-closed 与补账顺序 | 已完成 |
| [04-sop/fault-kv-exhaust.md](04-sop/fault-kv-exhaust.md) | KV cache 打满：排队型 / 驱逐型怎么分、恢复判据 | 已完成 |
| [03-compliance/no-egress.md](03-compliance/no-egress.md) | 不出域证据：启动参数 / socket / 抓包 / 依赖面 + 两段真机粘贴位 | 部分（真机片段待填） |
| [05-interview-25.md](05-interview-25.md) | 25 题追问 + 参考答案要点 + 自评表 | 已完成 |
| [07-方案书.md](07-方案书.md) | 技术方案书（30 页+，含成本/合规/运维/交付） | 已完成 |
| [08-实验报告.md](08-实验报告.md) | 实验报告（30 页+，含 10 条反例与红队处置） | 部分（性能表待实测） |
| [09-red-team.md](09-red-team.md) | 红队评审 15 条与逐条处置 | 已完成 |
| [10-架构设计.md](10-架构设计.md) | 整体架构：分层、请求链路、流式、审计降级、限流、契约、部署、进度（含三张图） | 已完成 |
| [figures/](figures/) | 架构三图（`tools/render_architecture.py` 确定性渲染：总览 / 请求链路 / 审计与限流） | 已完成 |
| [evidence/](evidence/) | 真机采集证据（当前一份 `netstat-sample-2026-12-06.txt`） | 持续补充 |
| [06-deployment.md](06-deployment.md) | 部署手册：单机演示 → 多机（存储机独立编排、5 条硬要求、故障域与降级路径） | 已完成 |
| [../AGENTS.md](../AGENTS.md) | 项目特化约束入口：技术栈、目录分层、命令入口、质量门判据、平台坑位 | 已完成 |
| [../openspec/](../openspec/) | 提案标准（spec-driven-standard）与 10 个 base spec；改行为前先提 change | 已完成 |

## 与 01–19 系列手册的关系

这 15 份手册**不在本仓库内**，位于同级目录 `../ai-项目工程化/`。本实验室是它们的**可执行落地**，不是重复：

- `15-私有化部署与成本模型.md` 给结论（32B INT4 单流 180 tok/s、15 并发 800–1200 tok/s、CPT 口径）；
  本项目一给**测量方法与复现脚本**，并把 CPT 与 per-1M-token 两套口径打通。
- `18-评测门禁与灰度工程.md` 讲门禁；本项目二把「审计 fail-closed」做成门禁的一个具体实现。
- 冲突时以本仓库的实测数据为准，并回写更新那边的 15 号手册。

---

## 当前进度（2026-12-07 收口）

| 维度 | 状态 | 证据 |
|---|---|---|
| 代码 | **完成**（T1–T18 全落地） | 630 项单测 / 644 项真库集成；`bash scripts/verify.sh` 末尾 `verify OK`；`bash scripts/demo.sh` 十四场景 |
| 数据 | **未开始**（唯一的大缺口） | `bench/results/` 只有 `.gitkeep`；01/08 待填表保持空白（约 7.6 h 机时） |
| 合规证据 | 部分 | 差距表 68 项（20 / 28 / 17 / 3）；不出域两段真机粘贴位待填 |
| 文档 | 完成 | 00 台账 58 行、01–10 全在、`docs/figures/` 三张架构图、`docs/evidence/` 真机采集 |
| 提案标准 | 完成 | `openspec validate --all --strict` 10 个 base spec 全过 |

> **2026-12-07 收口动作**：新增 [10-架构设计.md](10-架构设计.md) 与三张架构图（确定性渲染）；
> 清理了 158 个 `__pycache__`、1358 个 `.pyc`、62 个 `runs/pytest-*` 临时目录与 6 份运行日志，
> `.rollback/` 从 21 MB 收敛到 1.2 MB（只留最近两份备份），真机采集证据移到 `docs/evidence/`。

**下一步（按顺序，都要机时/机器）**：

1. 上 A100：`bash scripts/up.sh cloud` → `bash scripts/grid.sh` → 三档阶梯 → `bash scripts/prefix.sh --reuse 0,0.5,0.9` → `bash scripts/bf16.sh`。
2. `bash scripts/plots.sh` 出六张图，回填 `docs/01` §6 与 `docs/08` 的十张待填表。
3. 真机跑 `ss` / `tcpdump`，补 `docs/03-compliance/no-egress.md` 两个粘贴位。

## 已知缺口（诚实清单）

1. 本机 GPU 是 RTX 3080 Laptop 16G，跑不动 32B。A100 需云端按需租用，数据表待填。
2. ~~Docker daemon 在本沙箱内不可达~~ —— 已打通（docker 29.8.0 + Docker Desktop 4.91.0 + compose v5.5.1），`deploy/docker-compose.yml` 可真起 `postgres` 与 `redis`（见 `scripts/verify.sh` 的真库集成测试）。仍存在的限制：镜像需经镜像源拉取（`docker.1ms.run`），直连 Docker Hub 偶发「免费节点当前繁忙」；真起的是 PG 16 与 Redis 7，与生产同版本但不同参数。
3. 7B 自量化流程（B1）只写了脚本与验收清单，未在本机验证。
4. 等保差距表、备案清单为模板，需按贵司实际情况填。
5. 审计库不再是单点：主库写失败先落本地 JSONL（`AUDIT_SPOOL_DIR`），落定即算留痕，恢复后按序补录、插到当前链尾（`scripts/audit_replay.py`）。仍存在的限制：① 待补记录不在 `GET /v1/audit` 里，只能从 `GET /v1/audit/verify` 的 `pending` 感知；② 补录的排他锁是本地文件锁，只覆盖单机多进程，多实例部署时各持一份待补；③ **待补数据目录可以放共享盘，但补录的排他锁必须留在本地盘**（E21）——锁靠 `O_CREAT|O_EXCL` 的原子性，网络盘（SMB/NFS）不保证，两个补录者会同时拿到锁 → 同一条记录被插两次 → 链分叉。因此锁单独配一个目录（`AUDIT_SPOOL_LOCK_DIR`，留空 = 本机临时目录），锁名按待补目录绝对路径的摘要派生；锁目录不可用时本轮补录**跳过**并写明原因，绝不「没锁也补」。
6. ~~非流式返回自定义 `{"content": ...}`~~ —— 已统一为 OpenAI 形状（`choices[0].message.content` / `delta.content` / `finish_reason` / `usage`），网关自己的路由、过滤判定、审计行号改从响应头读。仍存在的限制：`created` 是网关生成时间，不是模型侧时间戳；用量里标为 `estimate` 的那部分（上游没回报、或只回报一半）仍是字数估算，不是分词器真值——台账 `tokens_source` 会把这类行单独标出来。
7. 流式的收流审计是**补偿性**的：客户端中途断流只能补记一行 `status=499`，无法再把请求变成 503——字节已经发出去了。开流那一行仍然是 fail-closed 的。
8. 该端点因同时承载 JSON 与 SSE 两种响应，OpenAPI 里不再声明 `response_model`，形状以 `gateway/contract.py` 为唯一出口，字段说明见 `docs/02-compliance-lab.md` §4.5。
9. 响应头只能装 latin-1，而判定串里会出现中文禁词：`X-Gateway-Filter` 按 UTF-8 percent-encoding 传输（`unquote` 一次即还原），审计台账里仍是明文。
10. 限流账本是**单进程内存**：uvicorn 起多 worker 时每个进程各算各的额度，实际可用阈值会被放大 N 倍。要横向扩展得先换共享存储，`gateway/limit/limiter.py` 的协议已把接口留出来了。
11. 计量主体取自令牌里的 `sub`，登录端点取 `request.client.host`：网关前面若挂反向代理又没做真实来源透传，所有用户会挤进同一个 IP 桶。
12. `BF16_BASE_URL` 没配时是**运行期降级**而不是启动失败：请求会走 awq，理由头里写着「已降级回 awq」。对演示友好，对生产是个陷阱——想强制要求 bf16 可用（比如合规要求长上下文必须走 32k 窗口）时，得自己盯 `X-Gateway-Route` 而不是假设配置生效了。
13. 两台上游在演示里是同一份假引擎的两个实例，只能证明「请求去了另一个进程」，证明不了真 vLLM 上 AWQ 与 BF16 的显存占用、并发上限、首包延迟差异——那些数字仍待 bench 回填。
14. 导出件是按哈希链的数学要求生成的：**不脱敏**、全列原样。它比 `/v1/audit` 分页接口能拿到的东西更多（含 `prompt_text`/`output_text` 全文），拿到文件的人等于拿到整份对话记录，因此按敏感数据管理（传输、留存、销毁都要走合规流程），而不是「一份报表」。另外导出件只覆盖已进链的行，`pending` 里的账在补录前不会出现在任何导出件里。
15. 队列是 Redis Stream 且 AOF 每秒刷盘：串行降级下**投进队列后就不再落本地文件**，所以 Redis 崩溃可能丢掉最后约 1 秒的消息，而那些消息不在任何本地文件里。要彻底消灭这个窗口只能改成并行双写（代价是正常路径多一次写盘）。
16. worker 是**单消费者**：这是保序的前提，也是吞吐上限。要横向扩展得先解决链的串行化（分布式锁或按分片排队列），本轮明确不做。
17. 用量汇总只统计**已入链**的行：还在本地待补或队列里的账，金额尚未确定，计进汇总会让数字来回跳；补链后它们会自然出现在下一次查询里。
18. 单价是**配置项**，不随上游调价自动跟随：改价只影响新行，旧行按行内快照复算——这也意味着「按今天的价重算历史账单」只能靠人工换算，系统不提供这个动作。
19. 加权分流按 `sub` 做**稳定哈希**，不是按请求随机：好处是同一租户不会在两台之间来回跳（prefix cache 与 KV 复用才可能命中），代价是「想要 70/30 的实际比例」只能靠租户数量收敛——十来个租户时偏差会很明显，只有大量主体时比例才接近配置。另一个副作用：把某个租户的 `sub` 改名，等于重新抛一次骰子。
20. **PG 后端的真库行为现在可以在本机验证**：docker 已可用，`deploy/docker-compose.yml` 可起 `postgres`（16-alpine，表由 `deploy/pg/init/01-audit.sql` 自动建），`tests/test_audit_pg_integration.py` 在配了 `PG_DSN` 时跑真库（不配则跳过）。日常回归仍然验证的是「我们发出去的 SQL 形状」与失败分类，真库那一层只在接了 `PG_DSN` 的环境里才被跑到——**合入前请先起一次真库**。真库接入时暴露过三个真问题（Windows 下 psycopg 异步驱动不支持 ProactorEventLoop；PG 读回的行形状与内存后端不一致导致哈希链假断；fixture 在另一个 loop 里关池导致 teardown 报 `CancelledError`），都已修掉。
21. 限流账本换成了共享账本，但**只在配了 `REDIS_URL` 时才共享**：留空即退回进程内内存账本，多副本部署下阈值仍会被放大 N 倍（与缺口 10 同一个坑，只是多了一个开关）。另外共享账本的判定依赖**各副本本地时钟**，机器时间漂移会让窗口边界算错——幅度是漂移量，通常可忽略，但 NTP 断了要有人管。
22. **Redis 共享账本的算法只在 Redis 7 上验过**：用 1 秒分桶 + `HINCRBY`（一桶两字段），判定脚本汇总最近 60 桶；退补靠凭据号定位原格。真 Redis 集成测试（`tests/test_limit_redis_integration.py`）覆盖了共享扣减、额度用尽跨副本生效、被拒不记账、退补回原格、重复退补空操作、退补不超预扣、窗口滑出、分桶键与凭据键同哈希槽。但**换成 Redis Cluster 时脚本是否还成立需要重新验**：多键 Lua 要求同槽，我们靠 `{端点:主体}` 哈希标签保证同槽，单机无 `CLUSTER KEYSLOT` 子命令时降级为「断言两键存在」。
23. **多机部署的拼图目前只到「可分别部署」这一步**：PG、Redis、网关可以分机部署（`deploy/docker-compose.storage.yml` 是存储机的独立编排，带强制口令；`deploy/docker-compose.yml` 里 redis 刻意与 postgres 分开，说明故障域隔离的做法），但**多机的一致性依赖仍要靠运维保证**，不是配置保证——具体：各副本的 `AUDIT_SPOOL_LOCK_DIR` 必须落在**本地盘**（缺口 5 / E21），否则两个补录者会同时拿到锁、链分叉；`REDIS_URL` 必须在所有副本指向同一个 Redis（否则限流退回进程内口径、阈值被放大 N 倍）；`PG_DSN` 同理；跨机的待补数据目录可以放共享盘，但只有单台机器会做补录（文件锁不跨机，跨机并集靠 PG 事务 + advisory lock）；机器时钟要同步（共享限流窗口依赖各副本本地时钟）。见 `docs/06-deployment.md`。
24. **审计补录在多机下没有全局互斥**：文件锁只覆盖单机多进程；两台机器的补录器可能同时启动，各自按序插入——PG 侧的 `pg_advisory_xact_lock` + `request_id` 唯一索引保证了不会插重复行、链也不会分叉，但**补录顺序在两台之间不确定**，台账的时序因此不是全局单调的（审计行自带 ts 与 id，排序仍可复原）。这一条在本轮明确不做。
25. **提案标准是手工安装的，`openspec` CLI 也曾长期缺席**：`openspec/` 目录与 `spec-driven-standard` schema 是按 `openspec-standard` 标准的模板手工落盘的（插件模板逐文件 md5 一致），此前本机没有 CLI，`scripts/verify.sh` 只能用 `scripts/check_spec.py` 这个离线兜底脚本校验 spec 形状。现在 CLI 已装（`npm i -g @fission-ai/openspec`，2.3.0），`verify.sh` 第 9 段改为**以官方 `openspec validate --all --strict` 为准**，离线脚本退为没装 CLI 时的兜底。首次用官方 CLI 严格校验时查出三处真缺陷并已修：`gateway-billing` 与 `gateway-weighted-routing` 的 base spec 残留 delta 标题 `## ADDED Requirements`（CLI 判成缺 `## Requirements` 段）、`gateway-audit-api` 的 Purpose 还是归档时留下的 `TBD` 占位。离线脚本查不出这三类问题——它只查 requirement 正文含 MUST/SHALL、至少一个 Scenario、正文 ≤500 字符。
26. **`AGENTS.md` 之前是缺的**：标准把项目特化约束（技术栈、分层、质量门工具、项目坑位）的落点定在项目根 `AGENTS.md`，`openspec/config.yaml` 的 `context:` 与 schema 都在那儿引用，但本仓一直没这个文件——生成子代理与架构审查子代理会因此拿不到「本项目跑什么命令、质量门是什么、平台上有什么坑」这层事实，只能读通用标准。现已补齐，并在 `verify.sh` 第 6/8 段加了存在性与关键锚点检查。
27. **图里的中文要靠系统装的 CJK 字体**：`analysis/plots.py` 按「Microsoft YaHei → SimHei → Noto Sans CJK SC → …」的顺序挑字体（本机挑到 YaHei），一个都没有时 matplotlib 只会告警、照旧出图，但中文标题会变成方块。容器里出图（`bash scripts/plots.sh`）要先装 `fonts-noto-cjk`，这不是代码缺陷，是运行环境要求。

28. 不出域证据里的 `ss` / `tcpdump` 原始片段需要 GPU 主机与抓包权限，`docs/03-compliance/no-egress.md` 对应两段留为粘贴位——本仓不代填，填之前该文档的合规结论是「未验证」。
29. 两份长文档的**性能数字仍是推导值**：`docs/08-实验报告.md` 的 E1-1～E1-4 表格等待真机机时（约 7.6 h，见其 §17），本仓无 GPU 主机，代码就绪但数据为空；红队评审已把这类「文档比数据跑得快」的风险列为最高优先级（`docs/09-red-team.md` 总评）
30. 性能结论全部来自**单租户实验环境**（台账 C10）：跨租户 prefix cache 隔离未做对照，报告里的复用率收益不外推到多租户；真要支持多租户，按租户加盐或独立实例，命中率会下降。
31. **`X-API-Key` 不会自己过期，也没有「只吊销一把」的粒度**：轮换只能改 `API_KEYS` 并重启进程，重启那一刻所有钥匙一起换掉；谁在用哪一把只能靠 `key_id`（sha256 前 8 位）在日志里认，台账里没有单独的「钥匙表」。受控环境够用，开放平台要补吊销接口与按钥匙的用量统计。
