#!/usr/bin/env bash
# T9：BF16 TP=2 对照（决策 B3 / B5）。
#
# 与 AWQ 那轮对照的前提：
#   1. AWQ 实例先关掉（两张卡各要 0.90 显存，抢不动）
#   2. 已离线导入 Qwen2.5-32B-Instruct（未量化）权重
#   3. 有同档基线：bash scripts/bench.sh --tier standard --qps 8 --out bench/results/sweep-standard.jsonl
#
# 先看预算再开跑：
#     bash scripts/bf16.sh --dry-run
# 起对照容器（双卡，独立 compose）：
#     bash scripts/up.sh bf16
# 跑一轮：
#     bash scripts/bf16.sh
set -euo pipefail

PY=".venv/Scripts/python.exe"
[ -x "$PY" ] || PY=".venv/bin/python"

exec "$PY" -m bench.run_bf16 "$@"
