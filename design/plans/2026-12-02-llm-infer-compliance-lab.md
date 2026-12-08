# 大模型推理调优与私有化合规双项目 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在共享底座上交付两个可运行、可复现的实践项目——项目一用 A100 80G + Qwen-32B-AWQ 压出吞吐-延迟曲线族、MFU 与单位 token 成本模型；项目二在同一模型上交付私有化合规网关（RBAC/哈希链审计/双向过滤/回退路由）。

**Architecture:** 单机 Docker Compose 承载 `vllm-awq`、`postgres`、`redis`、`prometheus`、`grafana`、`dcgm-exporter`；项目一以独立压测客户端（asyncio + SSE）直连 `vllm-awq`，保证延迟数据不被网关污染；项目二以 FastAPI 网关旁挂在同一 `vllm-awq` 之上。两项目共享同一份 compose 与同一份模型权重。

**Tech Stack:** vLLM 0.8.x 末版 · Qwen2.5-32B-Instruct-AWQ · Python 3.12（容器内）/ 3.14（本机纯 stdlib+httpx 部分）· FastAPI · httpx · asyncpg · PostgreSQL 16 · Prometheus + Grafana + DCGM Exporter · Docker Compose · Helm（骨架）

**Spec:** `design/2026-12-02-llm-infer-compliance-lab-design.md`（本轮对话产出的 38 条决策台账与项目设计，随本计划一并落盘为 `docs/00-decisions.md`）

## Global Constraints

- 模型权重：`Qwen/Qwen2.5-32B-Instruct-AWQ`，`--quantization awq_marlin`；首次启动必须抓 DEBUG 日志确认未 fallback 到反量化路径。
- vLLM 版本：`0.8.x` 末版，具体版本号与 commit 写入 `docs/01-experiment-report.md` 首页；报告所有数字仅对该版本有效。
- 硬件：A100 80G ×1（主实验）、A100 80G ×2 同节点（BF16 TP=2 对照）；`--gpu-memory-utilization 0.90`、`--max-model-len 8192` 为默认基线。
- SLA 三档（固定，不得在实验中途改）：交互 `TTFT p95<800ms / TPOT p95<60ms`；标准 `TTFT p95<1500ms / TPOT p95<100ms`；批处理 `TTFT p95<5000ms / TPOT p95<200ms`。
- 稳定性判定：阶梯加压找拐点 → 拐点处定压 600s → `违约率 < 1%` 且显存无单调增长，方记为「最大稳定吞吐」。
- 成本口径三列并排：`output only` / `in+out` / `加权 1:4`；分母固定为「GPU 小时价 ÷ 实测 tok/s」，公有云 API 报价仅作对比列。
- 合规：审计表 `audit_log` 必须 `REVOKE UPDATE, DELETE`；全文留痕开关默认 `false`。
- 本工作区**不是 git 仓库**：未获明确要求不执行 `git init` / `commit`；每个任务以「文件落地 + 校验命令通过」收尾。
- 既有文档 `15-私有化部署与成本模型.md` 已给出 32B INT4 单流 ~180 tok/s 与 CPT 口径，本项目数字与之一致时引用、不一致时必须在报告中解释差异来源。

## Review Focus

以下五类输入/条件是规格隐含但单条测试容易漏的，各自归属到下列任务：

1. **流式响应半包/断流**：SSE 在 JSON 中途断开时，客户端必须记 `status=error` 并把已收到的 token 数计入分母，不得静默丢弃（T3）。
2. **并发取 0 或超过引擎上限**：阶梯调度器必须拒绝 0、对超上限值记 `rejected_by_engine` 而非崩溃（T4）。
3. **请求超时与连接重置**：必须计入错误率分子，且违约率判定不得因此虚低（T4）。
4. **审计表被手工篡改**：`verify_chain()` 必须报出首个坏行号并指出断链，而不是只返回 False（T13）。
5. **流式输出中途命中过滤**：已下发内容 + `[content_filtered]` 标记必须与审计记录的 `policy_hits` 一致，不得出现「用户看到了但审计没记」（T14）。

---

## 任务总览与依赖

```
T1 ─┬─> T2 ─> T3 ─> T4 ─┬─> T5 ─> T6 ─┬─> T7
    │                    │             ├─> T8
    │                    │             ├─> T9
    │                    │             └─> T10
    └────────────────────┴─────────────┴─> T11 ─┬─> T12
                                                ├─> T13 ─> T16
                                                ├─> T14
                                                └─> T15
                        T5 ─> T17
                        T1..T17 ─> T18
```

| # | 任务 | 工期 | 阶段 |
|---|---|---|---|
| T1 | 决策台账 + 仓库骨架 + Makefile | 3h | W0 |
| T2 | 请求模型与四种负载 profile | 6h | W1 |
| T3 | 流式客户端（SSE 逐 token 计时） | 8h | W1 |
| T4 | SLA 判定 + 阶梯调度器 | 6h | W1 |
| T5 | 部署底座 compose + 监控 | 6h | W1 |
| T6 | 网格执行器 + 结果汇总 | 4h | W1 |
| T7 | 曲线与图表 | 4h | W2 |
| T8 | 前缀缓存三档实验 | 4h | W2 |
| T9 | BF16 TP=2 对照 | 4h | W2 |
| T10 | 成本模型 + MFU | 6h | W2 |
| T11 | 网关骨架 + JWT/APIKey 双通道 | 8h | W3 |
| T12 | RBAC 四角色 | 4h | W3 |
| T13 | 审计哈希链 + 只追加 | 6h | W3 |
| T14 | 过滤策略引擎 + 流式中断 | 8h | W3 |
| T15 | 双条件回退路由 | 4h | W3 |
| T16 | 故障注入 ×2 + SOP | 6h | W3 |
| T17 | 离线导入 + 不出域证据 | 6h | W3 |
| T18 | 合规材料 + 两份文档 + 25 题 + 红队 | 30h | W4 |

---

### Task 1: 决策台账 + 仓库骨架

**Files:**
- Create: `docs/00-decisions.md`、`docs/README.md`、`.env.example`、`Makefile`
- Create: `bench/{client,profiles,matrix,results}/.gitkeep`、`gateway/{auth,rbac,audit,filter,router}/.gitkeep`、`deploy/{prometheus,grafana,offline,helm}/.gitkeep`、`analysis/.gitkeep`、`tests/.gitkeep`

**Interfaces:**
- Produces: 目录约定（`bench/` 压测、`gateway/` 网关、`analysis/` 分析、`deploy/` 部署、`docs/` 文档）；`Makefile` 目标 `up / down / bench / grid / report / verify`

- [ ] **Step 1: 写决策台账**

`docs/00-decisions.md` 收录 38 条决策（A1–A6、B1–B6、C1–C7、D1–D4 含 D2.1、E1–E8、F1–F4、A2.1），每条四列：`编号 | 决议 | 理由 | 对实现的硬约束`。**理由列必须写「选 A 而非 B 的代价」**，例如 B2：选 0.8.x 末版而非 0.6.x 的代价是「公开 benchmark 数字不可直接引用，必须自测基线」。

- [ ] **Step 2: 校验台账完整性**

Run: `grep -cE '^\| (A|B|C|D|E|F)[0-9]' docs/00-decisions.md`
Expected: `>= 38`（含 A2.1、D2.1）

- [ ] **Step 3: 建目录骨架与占位**

```bash
mkdir -p bench/{client,profiles,matrix,results} gateway/{auth,rbac,audit,filter,router} \
         deploy/{prometheus,grafana,offline,helm} analysis tests docs/{03-compliance,04-sop}
for d in bench/client bench/profiles bench/matrix bench/results gateway/auth gateway/rbac \
         gateway/audit gateway/filter gateway/router deploy/prometheus deploy/grafana \
         deploy/offline deploy/helm analysis tests; do touch "$d/.gitkeep"; done
```

- [ ] **Step 4: 写 `.env.example`**

必含键（值用占位符，真实值不入库）：
```
VLLM_MODEL=Qwen/Qwen2.5-32B-Instruct-AWQ
VLLM_BASE_URL=http://127.0.0.1:8000
VLLM_API_KEY=[VLLM_API_KEY]
A100_HOURLY_PRICE=[A100_HOURLY_PRICE]
VENDOR_API_PRICE_IN=[VENDOR_API_PRICE_IN]
VENDOR_API_PRICE_OUT=[VENDOR_API_PRICE_OUT]
PG_DSN=postgresql://lab:[PG_PASSWORD]@127.0.0.1:5432/lab
JWT_SECRET=[JWT_SECRET]
FULL_AUDIT_TEXT=false
FALLBACK_TOKEN_THRESHOLD=8192
```

- [ ] **Step 5: 写 `Makefile`**

目标：`up`（compose up -d）、`down`、`bench PROFILE=realistic SLA=standard`、`grid`、`report`、`verify`（跑 pytest + 台账校验 + 目录校验）。每个目标一行注释说明前置条件。

- [ ] **Step 6: 校验骨架可用**

Run: `make -n verify && ls bench/client gateway/audit docs/03-compliance`
Expected: 打印 dry-run 命令且三个目录存在，退出码 0

---

### Task 2: 请求模型与四种负载 profile

**Files:**
- Create: `bench/client/spec.py`、`bench/profiles/base.py`、`bench/profiles/fixed.py`、`bench/profiles/realistic.py`、`bench/profiles/mixed.py`、`bench/profiles/prefix_reuse.py`
- Test: `tests/test_profiles.py`

**Interfaces:**
- Produces:
  - `RequestSpec(prompt: str, max_tokens: int, schema: dict | None, tag: str)`
  - `Profile.sample(n: int, seed: int) -> list[RequestSpec]`
  - `PROFILES: dict[str, Profile]`，键为 `fixed / realistic / mixed / prefix_reuse`
  - `prefix_reuse.Profile(reuse_ratio: float)`，`0 <= reuse_ratio <= 1`

- [ ] **Step 1: 写失败测试**

```python
def test_fixed_profile_is_deterministic():
    specs = PROFILES["fixed"].sample(5, seed=42)
    assert [len(s.prompt) for s in specs] == [len(s.prompt) for s in specs]
    assert all(s.max_tokens == 256 for s in specs)

def test_prefix_reuse_ratio_zero_has_unique_prefixes():
    specs = PROFILES["prefix_reuse"](0.0).sample(20, seed=1)
    assert len({s.prompt.split("\n")[0] for s in specs}) == 20

def test_prefix_reuse_ratio_one_shares_single_prefix():
    specs = PROFILES["prefix_reuse"](1.0).sample(20, seed=1)
    assert len({s.prompt.split("\n")[0] for s in specs}) == 1
```

- [ ] **Step 2: 运行确认失败**

Run: `python -m pytest tests/test_profiles.py -v`
Expected: FAIL（`ModuleNotFoundError` 或 `KeyError: 'fixed'`）

- [ ] **Step 3: 实现**

`fixed`：512 输入 / 256 输出常长。`realistic`：按 ShareGPT 长度分位数采样（输入 lognormal μ≈6.2, σ≈1.0，截断 128–4096；输出 64–1024）。`mixed`：95% 走 realistic、5% 强制 6000–8000 输入 + 1024 输出。`prefix_reuse(ratio)`：先造一条 800 token 的 system prompt，`ratio` 比例的请求复用它，其余各自独立。

- [ ] **Step 4: 运行确认通过**

Run: `python -m pytest tests/test_profiles.py -v`
Expected: 3 passed

---

### Task 3: 流式客户端（SSE 逐 token 计时）

**Files:**
- Create: `bench/client/client.py`
- Test: `tests/test_client_sse.py`

**Interfaces:**
- Consumes: `RequestSpec`
- Produces: `async def send_one(client: httpx.AsyncClient, base_url: str, api_key: str, spec: RequestSpec, timeout_s: float) -> RequestResult`
  - `RequestResult(ttft_ms: float | None, itl_ms: list[float], tokens_out: int, status: str, error: str | None, started_at: float)`
  - `status ∈ {"ok", "error", "timeout", "http_4xx", "http_5xx", "stream_truncated"}`

- [ ] **Step 1: 写失败测试（本地假 SSE 服务）**

用 `http.server` 起一个返回 3 个 chunk + 中途断开的端点，断言：
```python
def test_truncated_stream_is_recorded_not_dropped():
    r = asyncio.run(send_one(..., url="/truncate"))
    assert r.status == "stream_truncated"
    assert r.tokens_out == 2          # 已收到的两个 chunk 仍计数
    assert r.ttft_ms is not None

def test_ttft_is_time_to_first_token_not_full_response():
    r = asyncio.run(send_one(..., url="/slow_3chunks"))
    assert r.ttft_ms < 300            # 首 chunk 300ms 到达
    assert sum(r.itl_ms) > 600        # 但总时长 > 600ms
```

- [ ] **Step 2: 运行确认失败**

Run: `python -m pytest tests/test_client_sse.py -v`
Expected: FAIL

- [ ] **Step 3: 实现**

用 `httpx.AsyncClient.stream("POST", ...)` 逐行读 `data: {...}`；每收到一个含 `choices[0].delta.content` 或 `finish_reason` 的 chunk 记一次时间戳；`ttft_ms = 首内容块时间 − 请求发出时间`；`itl_ms[i] = 第 i 与 i+1 块间隔`；`tokens_out` 按 chunk 数计（内容为空但 finish_reason 非空的尾块不计）。`JSONDecodeError` → `stream_truncated`；`ReadTimeout` → `timeout`。

- [ ] **Step 4: 运行确认通过**

Run: `python -m pytest tests/test_client_sse.py -v`
Expected: 2 passed

---

### Task 4: SLA 判定 + 阶梯调度器

**Files:**
- Create: `bench/client/sla.py`、`bench/client/ladder.py`、`bench/client/runner.py`
- Test: `tests/test_sla.py`、`tests/test_ladder.py`

**Interfaces:**
- Consumes: `send_one`、`Profile`
- Produces:
  - `SLASpec(ttft_p95_ms: int, tpot_p95_ms: int)`；`SLA_PRESETS = {"interactive": SLASpec(800, 60), "standard": SLASpec(1500, 100), "batch": SLASpec(5000, 200)}`
  - `evaluate(results: list[RequestResult], sla: SLASpec) -> SLAResult(throughput_req_s, throughput_tok_s, ttft_p95, tpot_p95, error_rate, violations, passed: bool)`
  - `async def find_knee(run_stage, start_qps: float, step: float, max_qps: float, sla: SLASpec) -> KneePoint(stable_qps, failed_qps, curve: list[SLAResult])`
  - `async def run_stage(qps, duration_s, profile, sla) -> SLAResult`

- [ ] **Step 1: 写失败测试**

```python
def test_error_requests_count_into_error_rate():
    rs = [ok_result(), ok_result(), err_result(), err_result()]
    r = evaluate(rs, SLA_PRESETS["standard"])
    assert r.error_rate == 0.5
    assert r.passed is False      # 违约率 > 1%

def test_p95_uses_nearest_rank_not_interpolation():
    assert percentile([1,2,3,4,5], 95) == 5

def test_zero_qps_is_rejected():
    with pytest.raises(ValueError):
        asyncio.run(run_stage(qps=0, duration_s=1, ...))
```

- [ ] **Step 2: 运行确认失败**

Run: `python -m pytest tests/test_sla.py tests/test_ladder.py -v`
Expected: FAIL

- [ ] **Step 3: 实现**

`evaluate`：TPOT 由 `itl_ms` 均值求（单请求内先均值再跨请求分位）；吞吐 = 成功请求数 / 实际耗时；`violations` 分别统计 `ttft>sla.ttft`、`tpot>sla.tpot`、`error`；`passed = violations/n_total < 0.01 and error_rate < 0.01`。`find_knee`：从 `start_qps` 逐 `step` 递增，连续 2 次失败则停，返回最后通过的 qps 与失败的 qps。`run_stage`：`qps=0` 抛 `ValueError`；用令牌桶按 qps 发请求，`duration_s` 到点后 `cancel` 未完成请求并计入 `timeout`。

- [ ] **Step 4: 运行确认通过**

Run: `python -m pytest tests/test_sla.py tests/test_ladder.py -v`
Expected: 5 passed

---

### Task 5: 部署底座 compose + 监控

**Files:**
- Create: `deploy/docker-compose.yml`、`deploy/prometheus/prometheus.yml`、`deploy/grafana/provisioning/datasources/prom.yml`、`deploy/dcgm/README.md`
- Create: `deploy/vllm/Dockerfile.vllm`（基于官方镜像仅加 healthcheck 与 tini）

**Interfaces:**
- Produces: 服务名 `vllm-awq`（:8000）、`postgres`（:5432）、`redis`（:6379）、`prometheus`（:9090）、`grafana`（:3000）、`dcgm-exporter`（:9400）；`vllm-awq` 暴露 `/metrics`

- [ ] **Step 1: 写 compose（含健康检查与 depends_on）**

`vllm-awq` 命令固定为：
```yaml
command: >
  --model ${VLLM_MODEL} --quantization awq_marlin
  --max-model-len 8192 --gpu-memory-utilization 0.90
  --enable-prefix-caching --guided-decoding-backend xgrammar
  --max-num-seqs 64 --max-num-batched-tokens 4096
  --port 8000
```
healthcheck：`curl -sf http://localhost:8000/health || exit 1`，`start_period: 600s`（32B 加载慢，给足）。

- [ ] **Step 2: 起服务并抓 kernel 日志**

Run: `docker compose -f deploy/docker-compose.yml up -d vllm-awq && docker compose logs vllm-awq | grep -iE 'kernel|marlin|quant' | head -20`
Expected: 出现 `marlin` 相关日志；若出现 `dequant`/`fallback`，停止并回到 `--quantization` 参数排查，**不得继续压测**

- [ ] **Step 3: 校验指标端点**

Run: `curl -s localhost:8000/metrics | grep -E 'vllm:prefix_cache_hit_rate|vllm:kv_cache_usage_perc|vllm:num_requests_waiting' | head`
Expected: 三行均有值

- [ ] **Step 4: 校验 Grafana 数据源**

Run: `curl -s -u admin:admin localhost:3000/api/datasources | grep -c prometheus`
Expected: `>= 1`

---

### Task 6: 网格执行器 + 结果汇总

**Files:**
- Create: `bench/matrix/grid.yaml`、`bench/run_grid.py`、`analysis/summarize.py`
- Test: `tests/test_grid_config.py`

**Interfaces:**
- Consumes: `find_knee`、`PROFILES`
- Produces: `results/E1-1__seqs{N}__btok{M}.jsonl` + `results/summary.csv`（列：`exp,seqs,btok,sla,qps,throughput_req_s,throughput_tok_s,ttft_p95,tpot_p95,error_rate,passed`）

- [ ] **Step 1: 写失败测试**

```python
def test_grid_expands_to_twelve_combinations():
    g = load_grid("bench/matrix/grid.yaml")
    assert len(g.cells) == 12
    assert {c.seqs for c in g.cells} == {32, 64, 128, 256}
```

- [ ] **Step 2: 运行确认失败**

Run: `python -m pytest tests/test_grid_config.py -v`
Expected: FAIL

- [ ] **Step 3: 实现**

`grid.yaml`：
```yaml
exp: E1-1
profile: fixed
sla: standard
max_num_seqs: [32, 64, 128, 256]
max_num_batched_tokens: [2048, 4096, 8192]
```
`run_grid.py`：遍历 cell → `docker compose up -d` 改环境变量 → 等 `/health` → `find_knee` → 写 jsonl + summary 行。每 cell 前记录 `free -g` 与 `nvidia-smi --query-gpu=memory.used --format=csv` 以发现残留显存。

- [ ] **Step 4: 运行确认通过**

Run: `python -m pytest tests/test_grid_config.py -v`
Expected: 1 passed

---

### Task 7–T18（概要；执行到该任务时再展开为 TDD 步骤）

| # | 文件 | 接口/验收 |
|---|---|---|
| T7 | `analysis/plots.py` | `plot_throughput_vs_latency(summary_csv, out_dir)` 出 6 张 PNG；断言输出文件数 == 6 |
| T8 | `bench/run_prefix.py` | 复用率 0/0.5/0.9 三档 × 递增并发，输出 `results/E1-3__reuse{R}.csv`；断言 `reuse=0.9` 的 TTFT_p50 低于 `reuse=0` 至少 20%（若不达，报告须解释） |
| T9 | `deploy/compose.bf16.yml`、`bench/run_bf16.py` | `--tensor-parallel-size 2`、`--max-model-len 4096`；同 SLA 标准档跑一轮出对照行 |
| T10 | `analysis/cost_model.py`、`analysis/mfu.py` | `unit_cost(tok_s, gpu_price, in_out_ratio) -> dict[str,float]` 返回三口径；`mfu_decode(tok_s, params=32.8e9, peak=312e12) -> float`；`breakeven_tok_s(api_price, gpu_price) -> float`；测试：`mfu_decode(1000) ≈ 0.21` |
| T11 | `gateway/main.py`、`gateway/auth/*.py`、`gateway/db.py` | `/v1/chat/completions` 透传；`POST /auth/token`；API Key 头 `X-API-Key`；测试：无凭证 401、过期 401、有效 200 |
| T12 | `gateway/rbac.py` | `require(role)` 依赖；`auditor` 调推理 → 403 且落审计；测试 4 角色 × 2 端点矩阵 |
| T13 | `gateway/audit/store.py`、`gateway/audit/verify.py`、`deploy/pg/init.sql` | `append(rec) -> AuditRow(hash, prev_hash)`；`verify_chain() -> ChainCheck(ok, first_bad_id)`；`init.sql` 含 `REVOKE UPDATE, DELETE ON audit_log FROM lab_app` |
| T14 | `gateway/filter/base.py`、`gateway/filter/rules.py`、`gateway/stream.py` | `IFilter.check(text, direction) -> Verdict(hit, policy_id, action)`；`StreamGuard` 按 32 token/句末聚合判定；测试：中途命中 → 已发内容 + `[content_filtered]` 且审计 `policy_hits` 非空 |
| T15 | `gateway/router/fallback.py` | `decide(tokens_in, has_json_schema, has_tools) -> "awq"｜"bf16"`；阈值来自 `FALLBACK_TOKEN_THRESHOLD`；测试四象限 |
| T16 | `docs/04-sop/fault-kv-exhaust.md`、`fault-audit-down.md` | 每份含：触发步骤、可观测现象、网关行为、恢复步骤、复现命令 |
| T17 | `deploy/offline/import.sh`、`docs/03-compliance/no-egress.md` | 导入脚本含 sha256 校验与失败回滚；文档含 `ss -tnp` 与 `tcpdump -c 200` 原始输出片段 |
| T18 | `docs/01-experiment-report.md`、`docs/02-private-deploy-plan.md`、`docs/03-compliance/*`、`docs/05-interview-qa.md` | 两份 30p+；差距表 60–80 项 xlsx；25 题含参考答案要点 |

---

## 待确认增量项（不擅自执行）

`15-私有化部署与成本模型.md` 第 3.1 节写明「跨租户请求不得共享 prefix cache（安全）」。这条与 T8 的前缀缓存实验存在张力：高复用率带来收益，多租户下却必须隔离。是否在 T8 中追加一组「`--prefix-caching-hash-algo` 加盐 / 按租户隔离」的对照？需你确认后我再改 T8 的验收标准（预计 +2h 机时）。
