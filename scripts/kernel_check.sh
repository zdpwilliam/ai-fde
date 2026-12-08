#!/usr/bin/env bash
# B6 决议的落地检查：确认 AWQ 走的是 Marlin kernel，而不是反量化慢路径。
# 依据：vLLM 启动日志会打印所选量化 kernel；出现 dequant/fallback 必须停下先修参数，
# 否则报告里「AWQ 是 BF16 的 X 倍」可能完全错误。
set -uo pipefail
cd "$(dirname "$0")/.."

SVC="${1:-vllm-awq}"

echo "== 检查 $SVC 的 AWQ kernel 选择 =="
LOG=$(docker compose -f deploy/docker-compose.yml logs "$SVC" 2>/dev/null || true)

if [ -z "$LOG" ]; then
  echo "FAIL 拿不到 $SVC 日志（容器未起？）"
  exit 1
fi

echo "-- 匹配 marlin / awq --"
printf '%s\n' "$LOG" | grep -iE 'marlin|awq' | head -20 || echo "(无匹配)"

echo
echo "-- 危险信号：反量化 / 回退 --"
if printf '%s\n' "$LOG" | grep -iE 'dequant|fallback to|not supported.*awq|cuda.*not support' | head -10; then
  echo
  echo "FAIL 检测到反量化或回退迹象。压测前必须解决，否则数字不可用。"
  exit 1
else
  echo "OK 未发现反量化/回退证据"
fi
