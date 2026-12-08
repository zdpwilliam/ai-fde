#!/usr/bin/env bash
# T8：前缀缓存三档对照（决策 C6）。
#
# 单一变量：复用率 0 / 0.5 / 0.9 × 递增并发 1..32，每格 120s ≈ 36 格 ≈ 72 分钟机时。
# 先看预算再开跑：
#     bash scripts/prefix.sh --dry-run
# 真跑（需 GPU 节点 + 已导入权重 + 引擎已开 --enable-prefix-caching）：
#     bash scripts/prefix.sh
# 出图（第 5 张「前缀缓存复用率」直接吃 E1-3__reuse*.csv）：
#     bash scripts/plots.sh
#
# 口径：单租户实验环境。跨租户不得共享 prefix cache 的安全约束不在本轮实验范围，
# 报告里必须写明，不能把这里的高复用率收益外推成多租户结论（台账 C6）。
set -euo pipefail

PY=".venv/Scripts/python.exe"
[ -x "$PY" ] || PY=".venv/bin/python"

exec "$PY" -m bench.run_prefix "$@"
