#!/usr/bin/env bash
# 阶梯压测：三档 SLA 各找一次拐点。
# 需要引擎已起（bash scripts/up.sh local）。连不上会立刻报错退出 2。
set -euo pipefail

PY=".venv/Scripts/python.exe"
[ -x "$PY" ] || PY=".venv/bin/python"

for tier in interactive standard batch; do
  echo "=== $tier ==="
  "$PY" -m bench.run --profile realistic --mode sweep \
    --qps 1,2,4,8,16,32 --tier "$tier" --duration 120 --concurrency 64 \
    --out "bench/results/sweep-${tier}.jsonl"
done

echo
echo "结果在 bench/results/sweep-*.jsonl"
echo "下一步：把拐点填进 docs/01-infer-engine-lab.md §6，再跑 600s 定压确认。"
