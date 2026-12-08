#!/usr/bin/env bash
# 把阶梯压测结果渲染成报告。数据没跑过时，它输出的是一句「先跑压测」，不是空表。
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
# Windows 控制台默认 cp936，不显式指定会把中文打成乱码
export PYTHONIOENCODING=utf-8

PYBIN=".venv/Scripts/python.exe"
[ -x "$PYBIN" ] || { echo "[FATAL] 缺少 $PYBIN，先按 docs/README.md 建环境"; exit 2; }

IN="${1:-bench/results/stage.jsonl}"
OUT="${2:-docs/01-report-draft.md}"

if [ ! -f "$IN" ]; then
  echo "[WARN] 没找到 $IN，报告将标注「尚无压测数据」"
fi

"$PYBIN" -m analysis.report --input "$IN" --out "$OUT" \
  --gpu-price "${A100_HOURLY_PRICE:-15}" \
  --api-price "${VENDOR_API_PRICE_IN:-10}" \
  --utilisation "${GPU_UTILISATION:-1.0}"

echo
echo "下一步：把 $OUT 里的表格填进 docs/01-infer-engine-lab.md 的待填章节"
