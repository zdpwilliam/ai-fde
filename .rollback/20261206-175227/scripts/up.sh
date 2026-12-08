#!/usr/bin/env bash
# 起底座。用法：
#   bash scripts/up.sh            # 非 GPU 部分（pg/prom/grafana）
#   bash scripts/up.sh local      # + 7B（16GB 显存）
#   bash scripts/up.sh cloud      # + 32B（A100 80G）
#   bash scripts/up.sh bf16       # + BF16 TP=2（双卡）
set -euo pipefail
cd "$(dirname "$0")/.."

PROFILE="${1:-}"
COMPOSE="docker compose -f deploy/docker-compose.yml"

if ! docker info >/dev/null 2>&1; then
  echo "Docker daemon 不可达。宿主机请先启动 Docker Desktop，并确认：" >&2
  echo "  docker context ls && docker info --format '{{.ServerVersion}}'" >&2
  exit 1
fi

if [ -n "$PROFILE" ]; then
  echo "==> 启动 profile: $PROFILE"
  $COMPOSE --profile "$PROFILE" up -d
else
  echo "==> 启动基础服务（无 GPU 模型）"
  $COMPOSE up -d
fi

echo "==> 等待 postgres 健康"
for i in $(seq 1 40); do
  if $COMPOSE ps postgres 2>/dev/null | grep -q healthy; then break; fi
  sleep 2
done

if [ -n "$PROFILE" ] && [ "$PROFILE" != "" ]; then
  echo "==> 等待 vLLM /health（32B 首次加载可能 5-10 分钟，日志：$COMPOSE logs -f）"
  for i in $(seq 1 180); do
    if curl -sf http://127.0.0.1:8000/health >/dev/null 2>&1; then
      echo "vLLM ready"
      break
    fi
    sleep 5
  done
fi

echo "==> 完成。Prometheus http://127.0.0.1:9090  Grafana http://127.0.0.1:3000"
