#!/usr/bin/env bash
# 审计链锚点：把当前链尾 hash 抄到系统外。
#
# 为什么必须做这一步：哈希链只能让篡改「无法静默」，拿到库写权限的人可以整链重算。
# 真正的锚点是把链尾定期抄到另一个地方（另一台机、邮件、时间戳服务）。
# 这是本实验里唯一「不算技术、但决定合规是否成立」的步骤。
set -euo pipefail

OUT_DIR="${1:-deploy/anchors}"
STAMP="$(date +%Y%m%dT%H%M%S)"
mkdir -p "$OUT_DIR"
OUT="$OUT_DIR/anchor-$STAMP.txt"

if ! command -v docker >/dev/null 2>&1; then
  echo "[SKIP] 没有 docker 命令" >&2
  exit 2
fi

# 从 PostgreSQL 取最后一行（lab_readonly 是只读账号，见 01-audit.sql）
docker exec -i llm-lab-postgres-1 psql -U lab -d audit -At -c \
  "SELECT id || ' ' || row_hash FROM audit_log ORDER BY id DESC LIMIT 1;" \
  > "$OUT" 2>/dev/null || {
    echo "[WARN] 取不到链尾（库未起或表为空）。先跑 bash scripts/up.sh 与一次推理。" >&2
    exit 1
  }

{
  echo "# 锚点 $(date -Is)"
  echo "# 主机 $(hostname)"
  echo "# 说明：把本文件发到邮件/另一台机器，即构成外部锚点。"
  cat "$OUT"
} > "$OUT.tmp" && mv "$OUT.tmp" "$OUT"

echo "已写 $OUT"
cat "$OUT"
