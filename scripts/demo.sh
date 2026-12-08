#!/usr/bin/env bash
# 一键演示：两台假引擎 + 网关 + 十一个场景。
# 不需要 GPU、不需要 Docker、不需要外网。
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

PYBIN="${PYBIN:-.venv/Scripts/python.exe}"
[ -x "$PYBIN" ] || PYBIN=".venv/bin/python"
[ -x "$PYBIN" ] || { echo "[FATAL] 找不到 .venv，先按 docs/README.md 重建环境"; exit 1; }

FAKE_PORT="${FAKE_PORT:-8100}"
FAKE_BF16_PORT="${FAKE_BF16_PORT:-8101}"
GW_PORT="${GW_PORT:-8080}"
export PYTHONIOENCODING=utf-8
mkdir -p runs

cleanup() {
  [ -n "${GW_PID:-}" ] && kill "$GW_PID" 2>/dev/null
  [ -n "${FAKE_PID:-}" ] && kill "$FAKE_PID" 2>/dev/null
  [ -n "${FAKE_BF16_PID:-}" ] && kill "$FAKE_BF16_PID" 2>/dev/null
  wait 2>/dev/null
}
trap cleanup EXIT INT TERM

echo "→ 假引擎(awq)   http://127.0.0.1:$FAKE_PORT"
FAKE_PORT=$FAKE_PORT FAKE_NAME=awq "$PYBIN" tools/fake_upstream.py > runs/fake.log 2>&1 &
FAKE_PID=$!

# 第二台假引擎：BF16 端点。没有它，「路由到 bf16」只能看响应头，
# 看不到「请求真的发到了另一台」——而两者是不同的事实。
echo "→ 假引擎(bf16)  http://127.0.0.1:$FAKE_BF16_PORT"
FAKE_PORT=$FAKE_BF16_PORT FAKE_NAME=bf16 "$PYBIN" tools/fake_upstream.py > runs/fake-bf16.log 2>&1 &
FAKE_BF16_PID=$!

echo "→ 网关    http://127.0.0.1:$GW_PORT  （上游 = 假引擎）"
VLLM_BASE_URL="http://127.0.0.1:$FAKE_PORT" \
BF16_BASE_URL="http://127.0.0.1:$FAKE_BF16_PORT" \
BILLING_PRICE_IN_MICROS_PER_MTOK=2000000 \
BILLING_PRICE_OUT_MICROS_PER_MTOK=8000000 \
ROUTE_WEIGHTS='{"awq": 50, "bf16": 50}' \
  "$PYBIN" -m uvicorn gateway.main:app --host 127.0.0.1 --port "$GW_PORT" \
  > runs/gateway.log 2>&1 &
GW_PID=$!

ready=0
for _ in $(seq 1 60); do
  if "$PYBIN" -c "
import sys, httpx
try:
    if httpx.get('http://127.0.0.1:$GW_PORT/v1/models', timeout=1.0).status_code < 500:
        sys.exit(0)
except Exception:
    pass
sys.exit(1)
" 2>/dev/null; then ready=1; break; fi
  sleep 0.5
done

if [ "$ready" -eq 0 ]; then
  echo "[FATAL] 网关没起来，runs/gateway.log 末尾："
  tail -20 runs/gateway.log
  exit 1
fi

GW="http://127.0.0.1:$GW_PORT" FAKE="http://127.0.0.1:$FAKE_PORT" \
  FAKE_BF16="http://127.0.0.1:$FAKE_BF16_PORT" "$PYBIN" tools/demo_flow.py
rc=$?

if [ "$rc" -ne 0 ]; then
  echo
  echo "--- runs/gateway.log 末尾 ---"
  tail -20 runs/gateway.log
fi
exit "$rc"
