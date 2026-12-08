#!/usr/bin/env bash
# T6：二维网格批量执行（决策 C4）。
#
# 12 格 × 6 档 × 120s ≈ 3 小时机时，每格都要强制重建一次 vLLM 容器改启动参数。
# 先看预算再开跑：
#     bash scripts/grid.sh --dry-run
# 真跑（需 GPU 节点 + Docker daemon + 已导入模型权重）：
#     bash scripts/grid.sh
# 汇总（可在压测中途跑，只读盘上已有 final 行）：
#     .venv/Scripts/python.exe -m analysis.summarize
set -euo pipefail

PY=".venv/Scripts/python.exe"
[ -x "$PY" ] || PY=".venv/bin/python"

exec "$PY" -m bench.run_grid --grid bench/matrix/grid.yaml "$@"
