#!/usr/bin/env bash
# 阶梯压测：按档位各找一次拐点，写出 `bench/results/sweep-<tier>.jsonl`。
# 需要引擎已起（bash scripts/up.sh local）。连不上会立刻报错退出 2。
#
# 用法：
#   bash scripts/bench.sh                          # realistic，三档全跑
#   bash scripts/bench.sh --profile fixed          # 换 profile
#   bash scripts/bench.sh --tier standard          # 只跑一档（SLA 线对得上的那档）
#   bash scripts/bench.sh --qps 1,2,4,8,16,32 --duration 120
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
export PYTHONIOENCODING=utf-8

PY=".venv/Scripts/python.exe"
[ -x "$PY" ] || PY=".venv/bin/python"
[ -x "$PY" ] || { echo "[FATAL] 缺 Python（.venv），先按 docs/README.md 建环境"; exit 2; }

PROFILE="realistic"
TIERS="interactive,standard,batch"
QPS="1,2,4,8,16,32"
DURATION="120"
CONCURRENCY="64"

while [ $# -gt 0 ]; do
  case "$1" in
    --profile)   PROFILE="${2:?--profile 需要值}"; shift 2 ;;
    --tier)      TIERS="${2:?--tier 需要值（可逗号分隔）}"; shift 2 ;;
    --qps)       QPS="${2:?--qps 需要值}"; shift 2 ;;
    --duration)  DURATION="${2:?--duration 需要值}"; shift 2 ;;
    --concurrency) CONCURRENCY="${2:?--concurrency 需要值}"; shift 2 ;;
    -h|--help)   sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "[FATAL] 不认识的参数：$1"; exit 2 ;;
  esac
done

IFS=',' read -ra TIER_LIST <<< "$TIERS"
for tier in "${TIER_LIST[@]}"; do
  echo "=== $tier ($PROFILE) ==="
  "$PY" -m bench.run --profile "$PROFILE" --mode sweep \
    --qps "$QPS" --tier "$tier" --duration "$DURATION" --concurrency "$CONCURRENCY" \
    --out "bench/results/sweep-${tier}.jsonl" || exit $?
  # 只跑一档时文件名带 profile，免得和别的 profile 的同名结果互相覆盖
  if [ "${#TIER_LIST[@]}" -eq 1 ] && [ "$PROFILE" != "realistic" ]; then
    mv "bench/results/sweep-${tier}.jsonl" "bench/results/${PROFILE}-sweep-${tier}.jsonl"
  fi
done

echo
echo "结果在 bench/results/sweep-*.jsonl"
echo "下一步：bash scripts/report.sh 出表，bash scripts/plots.sh 出图，"
echo "       拐点定下来后再跑 600s 定压确认（台账 C2）。"
