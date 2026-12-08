#!/usr/bin/env bash
# G2 决议：真起后必须抓「健康检查 + /metrics 三指标」的原始输出。
# 输出同时落到 deploy/smoke-report.txt，作为 E8 与实验报告的实证附件。
set -uo pipefail
cd "$(dirname "$0")/.."

OUT="deploy/smoke-report.txt"
: > "$OUT"
fail=0

say() { printf '%s\n' "$*" | tee -a "$OUT"; }

say "== smoke @ $(date -Iseconds) =="

say ""
say "-- 1. vLLM /health --"
if curl -sf -m 10 http://127.0.0.1:8000/health -o /dev/null; then
  say "OK   /health 200"
else
  say "FAIL /health 不可达（服务未起或无 GPU）"
  fail=1
fi

say ""
say "-- 2. /v1/models --"
curl -sf -m 10 http://127.0.0.1:8000/v1/models 2>&1 | head -c 400 | tee -a "$OUT" >/dev/null
say ""

say ""
say "-- 3. /metrics 三指标（C7） --"
METRICS=$(curl -sf -m 10 http://127.0.0.1:8000/metrics 2>/dev/null || true)
if [ -z "$METRICS" ]; then
  say "FAIL /metrics 无响应"
  fail=1
else
  for m in "vllm:prefix_cache_hit_rate" "vllm:kv_cache_usage_perc" "vllm:num_requests_waiting"; do
    if printf '%s\n' "$METRICS" | grep -q "^# HELP ${m}"; then
      say "OK   $m 已注册"
      printf '%s\n' "$METRICS" | grep "^${m}" | head -3 | tee -a "$OUT" >/dev/null
    else
      say "FAIL $m 未注册（版本或参数不匹配）"
      fail=1
    fi
  done
fi

say ""
say "-- 4. postgres 只追加权限（E4） --"
if docker compose -f deploy/docker-compose.yml exec -T postgres psql -U lab -d lab -tAc \
    "select has_table_privilege('lab_app','audit_log','UPDATE')" 2>/dev/null | grep -qx f; then
  say "OK   lab_app 无 audit_log UPDATE 权限"
else
  say "WARN 无法验证 audit_log 权限（pg 未起或尚未 init）"
fi

say ""
say "-- 5. Prometheus 抓取 --"
if curl -sf -m 10 'http://127.0.0.1:9090/api/v1/targets?state=active' >/dev/null 2>&1; then
  say "OK   Prometheus API 可用"
  curl -sf 'http://127.0.0.1:9090/api/v1/query?query=vllm:num_requests_waiting' 2>/dev/null \
    | head -c 300 | tee -a "$OUT" >/dev/null
  say ""
else
  say "WARN Prometheus 未起或不可达"
fi

say ""
if [ "$fail" -eq 0 ]; then say "== smoke OK =="; else say "== smoke 有失败项，见上 =="; fi
say "报告已写入 $OUT"

exit "$fail"
