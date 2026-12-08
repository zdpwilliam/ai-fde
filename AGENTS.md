# AGENTS.md — 项目特化约束索引

> 本文件是 `openspec/config.yaml` 的 `context:` 与 `spec-driven-standard` schema 指定的
> **项目特化约束入口**。生成子代理与架构审查子代理会被指示先读本文件，再读
> `openspec/config.yaml` 的 rules，最后读 `openspec/specs/` 下的主 spec。
>
> 分层原则（三层分工见 `openspec/schemas/spec-driven-standard/README.md`）：
> - **本文件**：只放 schema 与 config 都没覆盖的项目事实（技术栈、目录、命令、质量门、坑位）。
> - **`openspec/config.yaml` rules**：通用流程门禁（关联场景清点、规则边界推演、契约变更详列…）。
> - **`openspec/specs/*/spec.md`**：行为契约的唯一权威锚。
>
> **凡是本文件与 `docs/00-decisions.md` 冲突，以决策台账为准**（台账是这个项目唯一决策来源，
> 实现与台账冲突时也以台账为准）。本文件只做索引与速查，不重复台账的论证。

---

## 1. 技术栈与运行环境

| 项 | 值 |
|---|---|
| 语言 | Python 3.12（`.venv`，CPython 3.12.13） |
| 框架 | FastAPI + uvicorn（`gateway/main.py` 为 ASGI 入口） |
| 存储 | PostgreSQL（审计台账，`psycopg` 异步驱动 + `psycopg_pool`）、Redis（待补队列 / 共享限流账本）、本地 JSONL 文件（待补台账第三级） |
| 依赖安装 | `uv pip install --python .venv/Scripts/python.exe -r requirements.txt`（本机无 pip） |
| 测试 | pytest 9.2.0 + pytest-asyncio 1.5.0，`asyncio_mode=auto`（`pytest.ini`） |
| 编排 | Docker Compose（`deploy/docker-compose.yml` 网关侧、`deploy/docker-compose.storage.yml` 存储机侧） |

**硬约束（台账 G1）**：所有测试与运行命令一律经 `.venv/Scripts/python.exe`；系统 Python 3.14
只用于 `compileall` 语法检查，**禁止**在 3.14 下跑测试。

---

## 2. 目录结构

```
gateway/        网关本体（唯一可部署单元）
  main.py         ASGI 应用：认证 → 授权 → 限流 → 输入过滤 → 路由 → 上游 → 输出过滤 → 审计 → 返回
  contract.py     对外响应拼装、错误体、响应头三件套（OpenAI 兼容形状）
  auth/           JWT 签发与校验（tokens.py）、长期钥匙表（apikeys.py，E24）
  rbac/           4 角色权限矩阵（admin / auditor / tenant / guest）
  filter/         规则过滤（rules.py）、流式过滤（stream.py）
  router/         端点注册表（endpoints.py）、回退阈值（fallback.py）、权重分流（weights.py）
  limit/          双额度限流（limiter.py 进程内 / redis_limiter.py 共享账本）
  audit/          哈希链台账（chain.py / store.py）、PG 后端（pg.py）、待补队列（queue.py）、文件待补（spool.py）、导出（export.py）
  billing.py      计费结算（微元整数，无浮点）
  usage.py        token 用量（上游真值优先，取不到才估算）
bench/          压测：profiles / sla / client(SSE) / stage / matrix / run.py
analysis/       成本模型（三口径 + MFU + 盈亏平衡）
deploy/         compose、Prometheus、Grafana、PG 建表脚本、Helm
scripts/        唯一命令入口（up / smoke / verify / demo / bench / check_spec / audit_* …）
tools/          demo_flow.py（黑盒演示客户端）、fake_upstream.py（假上游）
tests/          pytest 单测 + PG/Redis 真库集成测试
docs/           00-decisions（决策台账，58 条）、01/02 手册、03/04 合规与 SOP、05 面试、06 部署手册、07 方案书、08 实验报告、09 红队
openspec/       提案标准（config.yaml + schemas/spec-driven-standard + specs/ + changes/）
```

**分层方向**：`main.py` 只做编排；每项能力（过滤 / 路由 / 限流 / 审计 / 计费 / 用量）各自成模块，
不互相 import 具体实现，只依赖协议与数据结构。

---

## 3. 命令入口（台账 G3）

**逻辑只写在 `scripts/*.sh` 里**；`Makefile` 目标一律通过 `bash scripts/<name>.sh` 调用，
禁止两处各写一份实现。

```bash
bash scripts/verify.sh          # 自检：台账 / 目录 / 环境 / 一致性 / 语法 / 测试 / spec 形状 / 交付物
bash scripts/demo.sh            # 十四个场景黑盒演示（不需要 GPU）
.venv/Scripts/python.exe -m pytest tests -q     # 单测（默认永远跑在内存后端上）
bash scripts/up.sh local        # 起本地引擎（需 Docker daemon）
```

`scripts/verify.sh` 的分段编号 `[1]..[10]` 是本项目的质量门清单，改动后须同步其阈值
（台账条数、测试数、README 缺口数、`DOC_GAPS_EXPECTED`）。

---

## 4. 质量门

| 门 | 命令 | 判据 |
|---|---|---|
| 语法 | `compileall` | 全仓 `*.py` 通过 |
| 单测 | `pytest tests -q` | 默认 **630 passed, 14 skipped**；开真库集成 **644 passed** |
| 真库集成 | `AI_FDE_RUN_DB_INTEGRATION=1` + `AI_FDE_TEST_PG_DSN` / `AI_FDE_TEST_REDIS_URL` | PG / Redis 集成测试全过 |
| 契约 | `bash scripts/verify.sh` | 末尾 `verify OK` |
| spec 形状 | `openspec validate --all --strict` | 10 个 base spec 全过；`scripts/check_spec.py` 是同一口径的离线兜底 |
| 演示 | `bash scripts/demo.sh` | 十四个场景全部符合预期 |

**没有 ruff / black / mypy / pyproject.toml**——本项目质量门 = compileall + pytest + verify.sh。
不要引入新的 lint 工具当作门禁，除非同时改 `scripts/verify.sh` 与台账。

**测试隔离（重要）**：`build_server()` 是「给了地址就生效」的装配函数，所以部署用的
`PG_DSN` / `REDIS_URL` / `AUDIT_QUEUE_URL` **不能**直接暴露给单测——否则单测会静默连上真库，
且真库挂了会伪装成单测失败。集成测试一律用 `AI_FDE_TEST_*` 专用变量名 + 显式开关
`AI_FDE_RUN_DB_INTEGRATION=1`，两重保险。`tests/conftest.py` 负责把部署变量在单测环境里删掉。

---

## 5. 项目特有的坑位（这些是台账里读不出来的）

- **Windows 事件循环**：psycopg 异步驱动不支持 ProactorEventLoop，`tests/conftest.py` 在导入期
  切 `WindowsSelectorEventLoopPolicy()`（仅 win32）。删掉这行，PG 集成测试会在 Windows 上炸。
  同理，**部署入口也要切**：`uvicorn gateway.main:app` 与 `scripts/audit_worker.py` 直接跑会
  静默降级（返回 200 但 `X-Gateway-Audit-Id: 0`，账只进 Redis 队列）。用 `bash scripts/serve.sh`
  起网关；三个 audit_* 入口已内置 `gateway.runtime.use_selector_loop_if_windows()`。
- **PG 读出的行形状必须与内存后端一致**：哈希链复算依赖逐字段相同。`client_ip` 空值表示、
  `prompt_text`/`output_text` 缺键、`ts` 时区三处由 `gateway/audit/pg.py` 的 `_shape()` 统一。
  这是台账 E19「换的是介质，不是语义」的兑现点——改 `_shape()` 必须同步改内存后端的形状。
- **流的 `finally` 里不能 await**：流式断流的「退用量 + 补收口审计」必须放进独立任务
  （`_abort_stream`），否则协程被取消时补记会丢。
- **文件锁的 `O_CREAT|O_EXCL` 只有本地文件系统有原子性**：待补台账的排他锁目录（E21）
  必须留在本地盘，数据目录才可以上共享盘。锁名由数据目录绝对路径 sha256 前 16 位派生。
- **改文件别用 `Path.write_text()` 的默认换行**：Windows 上它把 LF 写成 CRLF，`scripts/*.sh` 立刻 `syntax error`（`for` 读不到配对的 `do`）。写脚本与源码时显式 `newline="\n"`，或写完 `sed -i 's/\r$//'` 过一遍；`verify.sh` 第 5 段有行尾守卫。
- **Windows 上 `bash` 可能是 System32 里的 WSL 启动器**：它对 `E:\...` 直接 E_ACCESSDENIED，`subprocess` 调它跑脚本永远红。脚本类测试要优先 Git Bash（`C:\Program Files\Git\bin\bash.exe`，管道输出为 UTF-8），并支持 `AI_FDE_BASH` 覆盖；别信 `shutil.which("bash")` 的第一个命中。
- **流式过滤不能靠"攒够窗口再判"**：那样只是把泄漏点从第 1 个 token 挪到第 N 个 token。
  正确做法是只放行「再往后接什么都拼不出禁词」的尾部（`gateway/filter/stream.py` 的
  `_holdback_len` / `_pii_hold_len`）。`flush_every` 只是延迟与 CPU 的旋钮，不是正确性的旋钮。
- **不要给失败路径留"看起来成功"的返回**：审计写不进去一律 503 fail-closed；
  响应体形状由 `gateway/contract.py` 统一，错误体必须带 `message/type/code/param` 四字段。

---

## 6. 方法论约定

- **改动前先读 `docs/00-decisions.md`**：台账是这个项目的唯一决策来源（58 条，含 A–G 七段）。
  改行为要**追加**台账行（含日期、编号、变更、原因），不删旧行。
- **提 change 走 `openspec-standard` 标准**：五件套 clarify / proposal / spec / design / tasks，
  规则见 `openspec/config.yaml` rules（关联场景清点、规则边界推演、契约变更详列、
  动笔前访谈门与用户确认门、测试随实现同组、禁人工门禁任务等）。
- **归档前必须同步 delta 与主 spec**：`openspec validate --all --strict` 通过才允许归档；
  base spec 里不得残留 `## ADDED Requirements` 这类 delta 标题，也不得残留 `TBD` 占位 Purpose。
- **README「已知缺口」必须编号连续**，新增缺口追加到末尾（`verify.sh` 的 `DOC_GAPS_EXPECTED` 会数）。
- **本仓不是 git 仓库**：改代码前把 `gateway/`、`tests/`、`tools/` 整目录备份到
  `.rollback/<时间戳>/`（台账 D21）。
