#!/usr/bin/env bash
# T7：把压测结果画成六张 PNG（docs/figures）。
# 缺哪份数据就跳过哪张图并打印原因 —— 空图会被当成「跑出来是 0」。
# 用法：bash scripts/plots.sh [--sla standard] [--results bench/results] [--out docs/figures]
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
export PYTHONIOENCODING=utf-8

PYBIN=".venv/Scripts/python.exe"
[ -x "$PYBIN" ] || { echo "[FATAL] 缺少 $PYBIN，先按 docs/README.md 建环境"; exit 2; }

if ! "$PYBIN" -c 'import matplotlib' >/dev/null 2>&1; then
  echo "[FATAL] 缺 matplotlib：uv pip install --python $PYBIN -r requirements.txt"
  exit 2
fi

"$PYBIN" -m analysis.plots --results bench/results --out docs/figures \
  --gpu-price "${A100_HOURLY_PRICE:-15}" "$@"
rc=$?

if [ "$rc" -eq 0 ]; then
  echo
  echo "图在 docs/figures/。报告里引用时按文件名（01_… 到 06_…），别按顺序号。"
elif [ "$rc" -eq 2 ]; then
  echo
  echo "[NOTE] 还没出图是因为没有压测数据：先 bash scripts/bench.sh / grid.sh，再回来跑本脚本。"
fi
exit "$rc"
