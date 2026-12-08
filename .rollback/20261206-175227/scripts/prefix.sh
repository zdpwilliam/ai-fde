#!/usr/bin/env bash
# 前缀缓存对照：同一 800 token system prompt，命中率差异应体现在 TTFT 与吞吐上。
# 前提：vLLM 已加 --enable-prefix-caching（docker-compose.yml 里已设）。
set -euo pipefail

PY=".venv/Scripts/python.exe"
[ -x "$PY" ] || PY=".venv/bin/python"

echo "=== prefix_heavy（90% 请求共享 800 token 前缀）==="
"$PY" -m bench.run --profile prefix_heavy --mode sweep \
  --qps 2,4,8,16 --tier standard --duration 180 \
  --out bench/results/prefix-sweep.jsonl

echo
echo "对照：同样参数跑 fixed（无共享前缀）"
"$PY" -m bench.run --profile fixed --mode sweep \
  --qps 2,4,8,16 --tier standard --duration 180 \
  --out bench/results/fixed-sweep.jsonl

echo
echo "看 vllm:prefix_cache_hit_rate（bash scripts/smoke.sh 或 Grafana）"
echo "注意：跨租户不得共享缓存——报告里要写清本项目为单租户实验环境。"
