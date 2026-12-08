# 故障注入 SOP · KV Cache 打满（显存耗尽 / 请求排队到超时）

## 这份 SOP 解决什么

KV cache 打满不是「慢一点」，是**两种完全不同的故障被同一个现象掩盖**：

- **排队型**：请求都还在，只是排在 `num_requests_waiting` 里，TTFT 从 600ms 爬到 30s，最后撞网关超时。
- **驱逐型**：vLLM 为了塞进新请求把老请求的 KV 挤掉（preemption），被挤的请求**从头重算**，
  用户看到的是「已经出了几个字，然后卡住不动」。

第二种最容易被误判成「网络抖动」或「网关 bug」——因为用户那边确实收到了几个 token。
这份 SOP 把两者分开：怎么造、从哪几个指标一眼认出来、网关在这两种情况下分别对用户说了什么、
恢复是改参数还是扩容。

## 触发步骤

### A · 排队型（不改显存，只加压力）

```bash
# 主实验容器先起（AWQ 单卡，--gpu-memory-utilization=0.90）
bash scripts/up.sh local

# 用 prefix_heavy：90% 请求带 800 token 共享前缀，KV 复用得越狠、突发时越吃缓存
.venv/Scripts/python.exe -m bench.run --profile prefix_heavy --mode sweep \
  --qps-value 64 --duration 60 --tier batch
```

### B · 驱逐型（把显存压到临界）

```bash
# 演练时故意把显存预算砍到 0.45，同时放大 max-num-seqs：两个都在推 KV 占用
docker compose -f deploy/docker-compose.yml run --rm \
  -e MAX_NUM_SEQS=256 vllm --gpu-memory-utilization=0.45 ...

# 更省事的做法：改 compose 里的环境变量后重启
MAX_NUM_SEQS=256 bash scripts/up.sh local
```

### C · 不用 GPU 也能演的版本

`tools/fake_upstream.py` 用一个 `FAKE_DELAY_MS` 就能模拟「上游不返回」，
用来验证网关侧的 502 与退款路径（不含 vLLM 的 KV 语义）：

```bash
FAKE_DELAY_MS=9000 bash scripts/up.sh local     # 超过网关 120s？不会，但要配合超时测试
bash scripts/demo.sh                            # 十四个场景里含上游失败路径
```

## 可观测现象

| 面 | 指标 / 位置 | 怎么读 |
|---|---|---|
| 缓存占用 | `vllm:kv_cache_usage_perc` | 贴到 1.0 且**持续**在 1.0 = 每一轮都在挤出别人 |
| 排队 | `vllm:num_requests_waiting` | 上升是排队型；持续高位且不回落说明已在超载 |
| 驱逐 | `vllm:num_preemptions_total`（0.8.x 名；旧版 `vllm:num_preemptions`） | 单位时间递增 = 驱逐型，用户会看到「出几个字后卡住」 |
| 前缀复用 | `vllm:prefix_cache_hit_rate` | 骤降说明缓存被挤空，T8 那套复用率结论在这段时间不成立 |
| 延迟 | 压测行的 `ttft_p50_ms` / `ttft_p95_ms` / `tpot_p95_ms` | P95 阶梯上升而 QPS 不涨 = 已经过拐点 |
| 错误 | 网关 502、错误体 `code: upstream_error` | `message` 里带异常类型：`TimeoutException` / `ReadTimeout` / `ConnectError` |
| 容器 | `docker inspect vllm --format '{{.State.ExitCode}}'` | `137` = 被 OOM killer 杀；`dmesg | tail` 里会有 `Out of memory: Killed process` |

> 指标名的诚实说明：vLLM 各版本对 preemption/前缀命中的指标名有过改动。上面写的是 0.8.5 的口径，
> 如果你的版本抓不到，先 `curl -s localhost:8000/metrics | grep vllm_` 确认实际名字再改 dashboard——
> **不要**因为名字对不上就认为「没有驱逐」。

## 网关行为（逐条，含为什么）

1. **超时一刀切 120s**（`HttpxUpstream(timeout_s=120)`）。上游不返回就在这一层断掉，
   不让客户端无限挂着——挂着的连接会同时占住网关 worker 和上游的排队位，越挂越死。
2. **非流式失败 → 502 + 退款**。`code: upstream_error`，`message` 里带上游地址与异常类型；
   这次请求的用量**全额退回**（`_refund_safe`），因为它一个字都没答。
3. **流式首包前失败 → 502 + 退款**，且客户端零字节。判据很硬：先把第一帧捞出来再决定回什么，
   所以「502」和「已经发了一半」不会同时出现。
4. **流式中途失败 → 末帧 `finish_reason="error"`**，审计行 `status=502`。
   这里不能回 502——HTTP 头早就发出去了；只能用一个合法的帧把「结束了，但没答完」告诉客户端。
   客户端若只看 `[DONE]` 而不看 `finish_reason`，就会把半截回答当完整回答，这是这一条存在的理由。
5. **限流先于上游**（`_throttle` 在过滤/审计/上游之前）。KV 打满时上游必然变慢，
   如果这时才做限流，等待队列会先被撑爆——过路费必须在门口收。
6. **审计照常 fail-closed**。上游失败也要留一行（`status=502`、`verdict_note=upstream_failed:<异常类型>`）。
   「因为上游挂了所以没记账」是最不该出现的组合。

## 恢复步骤

```bash
# 1. 先确认是哪一种
curl -s localhost:8000/metrics | grep -E 'kv_cache_usage_perc|num_requests_waiting|num_preemptions'
docker inspect vllm --format '{{.State.Status}} {{.State.ExitCode}}'

# 2. 驱逐型：降并发上限，让缓存有喘息
MAX_NUM_SEQS=32 bash scripts/up.sh local && bash scripts/smoke.sh

# 3. 排队型：降单请求上下文（KV 与 max_model_len 成正比）
docker compose ... --max-model-len=4096

# 4. 被 OOM 杀（137）：别再往上调 gpu-memory-utilization，那只会更快被杀；
#    要么降 max-num-seqs，要么换卡/换量化（B 段），要么把长上下文的请求单独路由。

# 5. 恢复后重跑同一档，拿同一把尺子对比
bash scripts/bench.sh --profile prefix_heavy --tier batch --qps 64 --duration 60
```

判据：**同一档的 `ttft_p95_ms` 回落到 SLA 线内，且 `num_preemptions` 不再增长**。
只看 QPS 回升不算恢复——QPS 可以在驱逐状态下靠「不断重算」硬撑出来。

## 复现命令（可直接粘）

```bash
# 指标面（真机）
curl -s localhost:8000/metrics | grep -E 'vllm:(kv_cache_usage_perc|num_requests_waiting|num_preemptions)'

# 压力面
.venv/Scripts/python.exe -m bench.run --profile prefix_heavy --mode sweep \
  --qps-value 64 --duration 60 --tier batch

# 网关面：上游失败对用户说了什么
curl -sS -D- http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"model":"qwen32b-awq","stream":true,"messages":[{"role":"user","content":"写一段长文"}]}'

# 单测口径（不依赖 GPU）
.venv/Scripts/python.exe -m pytest tests/test_gateway_stream.py -k "error or fail" -q
.venv/Scripts/python.exe -m pytest tests/test_stage.py -q
```

## 验收清单

- [ ] `kv_cache_usage_perc` 到 1.0 的那一刻，压测行的 `ttft_p95_ms` 明显上跳，而 `achieved_qps` 不再增长
- [ ] 驱逐型演练里 `num_preemptions` 单轮增长 > 0，且日志里有「重算」迹象
- [ ] 非流式失败返回 502 + `upstream_error`，审计行 `status=502`，用量已退回
- [ ] 流式首包前失败：客户端**零字节** + 502；中途失败：末帧 `finish_reason="error"`
- [ ] 恢复后同档 P95 回到 SLA 线内，且驱逐计数停止增长

## 常见问题

**Q：为什么不直接调大 `--gpu-memory-utilization`？**
答：0.90 已经留了 10% 给 CUDA context 与碎片。调到 0.95 往往不是「多出 5% 缓存」，
而是「启动时能过、跑起来 OOM」——因为碎片是按峰值算的。要更多 KV，先降 max-num-seqs 或上下文。

**Q：被驱逐的请求算不算 SLA 违约？**
答：算。它要么超时、要么重算，两条都体现在 TTFT 上。把驱逐从分母里剔掉，SLA 就成了自我安慰。
