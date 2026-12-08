# 项目一 · 推理引擎调优实验手册

> **状态**：代码与测试已完成（211 项全绿），硬件实测数据待压测填充。
> **形态**：可复现的实验 + 可复核的成本结论，不是「调优经验谈」。

---

## 1. 目标与边界

| 项 | 取值 | 理由 |
|---|---|---|
| 模型 | Qwen2.5-32B-Instruct-AWQ | 32B 是「单卡放得下、能力够用」的甜点档 |
| 量化 | AWQ-4bit | **A100 不支持 FP8**（FP8 需 Hopper/Ada 的 Transformer Engine），AWQ 是 A100 上可用的最优 4bit 路线 |
| 硬件 | A100 80GB | 32B AWQ 权重约 18–20GB，剩 60GB 给 KV cache 与并发 |
| 框架 | vLLM 0.8.x | PagedAttention + 连续批处理 + 前缀缓存开箱可用 |
| 回退 | BF16 TP=2 | 结构化输出与长上下文场景的质量兜底 |

**不在范围内**：训练/微调、多机多卡推理、FP8 方案、国产卡适配。

### 为什么不是「直接上 FP8」
FP8 的算力收益只在 Hopper（H100/H200）与 Ada（L40S）的 Transformer Engine 上成立。
A100 的 Tensor Core 没有 FP8 通路，强行用软件模拟 FP8 只会比 AWQ 更慢。
这是选型时**先查硬件代际、再查量化方案**的顺序问题——顺序反了会白做一轮。

---

## 2. 三档 SLA（压测的「通过/不通过」判据）

| 档位 | TTFT p95 | TPOT p95 | 典型场景 | 决策依据 |
|---|---|---|---|---|
| interactive | ≤ 800 ms | ≤ 60 ms | 客服对话、补全 | 超过 800ms 用户开始怀疑卡死 |
| standard | ≤ 1500 ms | ≤ 100 ms | 文档问答、摘要 | 主流 SaaS 的中位体验线 |
| batch | ≤ 5000 ms | ≤ 200 ms | 批量抽取、离线标注 | 只关心总时长 |
| 违约率 | < 1% | | 三档共用 | 用 `error_rate > 0.01` 判定，恰好 1% 算通过 |

代码：`bench/sla.py` 的 `SLA_TIERS` / `evaluate` / `find_knee`。

**两个实现细节值得单独讲**：
1. **失败请求不进延迟分位**。否则一次连接拒绝（0ms）会把 p95 拉低，压测「越失败越达标」。
2. **拐点取「最后一个通过的档位」而非「第一个失败的档位前一档」**。实测吞吐曲线会在临界点抖动，
   按「首次失败」取会把一次偶发抖动当成容量上限。

---

## 3. 压测方法

### 3.1 三种负载（缺一种结论就不成立）

| profile | 构造 | 用来回答 |
|---|---|---|
| `fixed` | prompt 1024 / output 256 恒定 | 基线：排除分布干扰，只看引擎极限 |
| `realistic` | 对数正态 prompt，20% 带 800 token system prompt | 真实业务下的吞吐 |
| `prefix_heavy` | 90% 请求共享 800 token 前缀 | 前缀缓存能省多少 |
| `mixed` | 10% 长尾（prompt 4k–8k） | 长尾会不会拖垮 p95 |

代码：`bench/profiles/specs.py`。

### 3.2 三阶段流程

```
阶段 A 阶梯（找拐点）
  qps: 1 → 2 → 4 → 8 → 16 → 32，每档 120s
  用 find_knee 取最后一个满足 SLA 的 qps = Q_knee

阶段 B 定压（确认稳定性）
  在 Q_knee 上跑 600s，要求违约率 < 1%
  这一阶段专门用来抓「短时压测过、长时压测崩」（KV 碎片累积、显存缓慢泄漏）

阶段 C 网格（选配置）
  max_num_seqs × max_num_batched_tokens，standard 档 12 组
  每组重配 → 等 /health → 压测 → 立刻落盘
```

代码：`bench/stage.py`（`run_stage` / `sweep`）、`bench/matrix.py`（`plan_grid` / `run_grid` / `best_cell`）。

**`run_grid` 的三个约束**（都是踩过才知道的）：
- 每格结果**立即 append + fsync**，否则第 9 格崩掉，前 8 格的 5 小时全白跑。
- 单格失败（重配失败 / 全部请求报错）**记 error 后继续下一格**，不中断整个网格。
- resume 时读 `load_done()`，坏行与**截断的最后一行**一律跳过——不能因为上次崩在半行上就再也起不来。

### 3.3 客户端要点

代码：`bench/client/stream.py`。

- `ignore_eos: true`：压测必须禁早停，否则模型答完就停，吞吐数字虚高。
- `stream_options.include_usage`：拿真实 completion_tokens，不靠估算。
- TTFT 只在**首个 content delta** 打点。role-only 首帧不算——它不含任何生成内容。
- SSE 解析必须是增量状态机（`bench/client/sse.py`）。按「一次 read = 一个事件」写，
  在服务被打满、TCP 分片与事件边界错位时，TTFT 与 token 数会全错。

---

## 4. 成本核算

代码：`analysis/cost_model.py`，测试 `tests/test_cost.py`。

### 4.1 三种口径必须并排给

以 GPU 15 元/卡时、500 tok/s、输入输出比 3:1 为例：

| 口径 | 公式 | 结果 |
|---|---|---|
| output only | price / (tok_s × 3600) | **33.33 元/百万** |
| in + out | 同上，tok_s 含输入 | **8.33 元/百万** |
| 加权（推荐） | billed = O + 0.25·I | **19.05 元/百万** |

**只报一个口径就是耍流氓**：报 output only 显得贵，报 in+out 显得便宜，
甲方拿你的数字去和公有云 API 比价时会对不上账。加权口径与主流 API 的定价结构一致。

### 4.2 利用率
`cost_with_utilisation(inputs, util)` = 成本 ÷ 利用率。
利用率取**压测期间平均**（不是峰值）：压测时 100%、夜里 5%，用峰值算成本会低估 3–10 倍。

### 4.3 MFU
`mfu_decode(500)` ≈ **0.105**（32B 参数、A100 BF16 峰值 312 TFLOPS）。
decode 阶段 MFU 只有 10% 是正常的——它是访存瓶颈，不是算力瓶颈。
`mfu_prefill(4096, 4.0)` ≈ 0.215，prefill 才有算力可打。
**别拿 MFU 当唯一指标**：decode 的 MFU 低不代表引擎差，要看 KV cache 占用与排队长度。

### 4.4 盈亏平衡
`breakeven_tok_s(gpu_price_per_hour, api_price_per_million)` = 15e6 / (10×3600) = **416.67 tok/s**。
含义：稳定吞吐高于 417 tok/s 时自建更便宜。

这与 `docs/15-私有化部署与成本模型.md` 的「自建月成本 ÷ 云单价 = 平衡 token 量」是同一件事的
两个视角：那边算月度总量，这边算瞬时吞吐。报告里两个都放，读者按自己的口径取用。

---

## 5. 已实现模块清单

| 模块 | 文件 | 测试数 |
|---|---|---|
| 请求模型与 profile | `bench/profiles/base.py` `specs.py` | 18 |
| SLA 判定与拐点 | `bench/sla.py` | 17 |
| SSE 增量解析 | `bench/client/sse.py` | 12 |
| 流式客户端（TTFT/ITL） | `bench/client/stream.py` | 10 |
| 阶梯压测与 sweep | `bench/stage.py` | 9 |
| 网格执行器（单档 + 阶梯） | `bench/matrix.py` | 33 |
| 网格配置（4×3=12 格） | `bench/grid_config.py` `bench/matrix/grid.yaml` | 17 |
| 引擎探活（两个 CLI 共用） | `bench/probe.py` | — |
| 网格汇总（jsonl → summary.csv） | `analysis/summarize.py` | 12 |
| 成本与 MFU | `analysis/cost_model.py` | 25 |
| 六张图（T7） | `analysis/plots.py` | 17 |

---

## 6. 待填数据表

> 跑完压测把数字填进来。每行都要能追到 `bench/results/*.jsonl` 的哪一次运行。
>
> 网格部分先生成 `bench/results/summary.csv`（11 列：`exp,seqs,btok,sla,qps,
> throughput_req_s,throughput_tok_s,ttft_p95,tpot_p95,error_rate,passed`），
> 下面两行「最优 max_num_seqs / max_num_batched_tokens」直接从它读数，
> 不要从日志里手抄 —— 手抄的那份没有可复算来源。

| 指标 | fixed | realistic | prefix_heavy | mixed |
|---|---|---|---|---|
| Q_knee（interactive） | | | | |
| Q_knee（standard） | | | | |
| Q_knee（batch） | | | | |
| 600s 定压违约率 | | | | |
| 前缀缓存命中率 | | | | |
| KV cache 峰值占用 | | | | |
| 最优 max_num_seqs | | | | |
| 最优 max_num_batched_tokens | | | | |

| 成本项 | 数值 | 来源 |
|---|---|---|
| 压测期间平均 GPU 利用率 | | DCGM `DCGM_FI_DEV_GPU_UTIL` 均值 |
| 加权单位成本（元/百万 token） | | `three_ways()["weighted"]` |
| 自建 vs API 平衡吞吐 | | `breakeven_tok_s()` |

---

## 7. 结论怎么写（面试能讲的三句话）

1. **选型有依据**：A100 不支持 FP8，所以走 AWQ-4bit；结构化与长上下文用 BF16 回退，
   代价是 2 卡和 2 倍显存，换的是约束违反率。
2. **容量有拐点**：阶梯压测找到 Q_knee，600s 定压确认违约率 < 1%，不是「跑一次看着还行」。
3. **成本可复核**：三种口径并排，加权 19 元/百万，平衡吞吐 417 tok/s，
   数字拿计算器就能验。

---

## 8. 运行方式

```bash
# 1. 环境（本机已就绪）
uv pip install --python .venv/Scripts/python.exe -r requirements.txt

# 2. 全量测试
.venv/Scripts/python.exe -m pytest -q

# 3. 起引擎（需 Docker daemon 可用；本机当前被沙箱挡住，见 deploy/host-report.txt）
bash scripts/up.sh local          # 7B 小样先通链路
bash scripts/kernel_check.sh      # 确认 AWQ 走 marlin kernel 而非反量化回退

# 4. 压测（引擎起来之后）
bash scripts/bench.sh             # 三档 SLA 各找一次拐点（约 3×20 分钟）
bash scripts/grid.sh --dry-run    # 先看这一轮要烧多少机时（12 格 × 6 档）
bash scripts/grid.sh              # 真跑网格：每格强制重建容器改启动参数
bash scripts/prefix.sh            # 前缀缓存复用率 0 / 0.5 / 0.9

# 5. 汇总（可在压测中途跑，只读盘上已有 final 行）
.venv/Scripts/python.exe -m analysis.summarize
# → bench/results/summary.csv（11 列，T7 出图的唯一输入）

# 6. 出图（缺数据会跳过并说明缺哪份，不会画空图）
bash scripts/plots.sh          # → docs/figures/01_… 到 06_…，共六张
```
