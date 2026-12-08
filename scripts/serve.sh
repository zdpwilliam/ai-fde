#!/usr/bin/env bash
# 起网关本体（单机 / 本地验收）。存储与观测由 docker 起：
#   bash scripts/up.sh        # postgres + redis（+ prometheus/grafana，如可拉镜像）
#   bash scripts/serve.sh     # 网关 @127.0.0.1:8080
# 真实上游：VLLM_BASE_URL=http://127.0.0.1:8000；假上游：bash scripts/demo.sh 用的是 8100。
set -euo pipefail
cd "$(dirname "$0")/.."

PYBIN="${PYBIN:-.venv/Scripts/python.exe}"
[ -x "$PYBIN" ] || PYBIN=".venv/bin/python"
[ -x "$PYBIN" ] || { echo "[FATAL] 找不到 .venv，先按 docs/README.md 重建环境" >&2; exit 1; }

exec "$PYBIN" scripts/serve.py "$@"
