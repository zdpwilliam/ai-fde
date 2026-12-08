#!/usr/bin/env bash
# T17 · 离线模型导入（内网侧落地）
#
# 设计原则：**先校验、后落盘；落盘后再校验一次；切换失败自动回滚。**
# 任何一个哈希不符，目标目录保持原样——不会出现「装了一半」的模型目录，
# 那种目录最难查：服务能起来，答出来的东西不对。
#
# 用法：
#     bash deploy/offline/import.sh --from /mnt/transfer/32b-awq --to /opt/models/32b-awq
#     bash deploy/offline/import.sh --from ./stage --to ./models/32b-awq --dry-run
#     bash deploy/offline/import.sh ... --force          # 允许覆盖已有目录（旧目录会保留为 .rollback.<时间>）
#
# 退出码：0 成功；2 前置/清单问题；3 源校验失败；4 落盘后校验失败；5 切换失败（已回滚）
set -euo pipefail

PY=".venv/Scripts/python.exe"
[ -x "$PY" ] || PY=".venv/bin/python"
[ -x "$PY" ] || { echo "[FATAL] 找不到 Python（先跑 bash scripts/host_bootstrap.ps1 或 uv 安装）" >&2; exit 2; }

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HASH_TOOL="$HERE/hash_tree.py"

SRC=""; DEST=""; MANIFEST=""; DRY_RUN=0; FORCE=0; RECORD_DIR=""

while [ $# -gt 0 ]; do
  case "$1" in
    --from) SRC="${2:-}"; shift 2 ;;
    --to) DEST="${2:-}"; shift 2 ;;
    --manifest) MANIFEST="${2:-}"; shift 2 ;;
    --record-dir) RECORD_DIR="${2:-}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --force) FORCE=1; shift ;;
    -h|--help) sed -n '2,20p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "[FATAL] 未知参数：$1" >&2; exit 2 ;;
  esac
done

[ -n "$SRC" ] && [ -n "$DEST" ] || { echo "[FATAL] 至少要给 --from 与 --to（--help 看用法）" >&2; exit 2; }
[ -d "$SRC" ] || { echo "[FATAL] 源目录不存在：$SRC" >&2; exit 2; }

# 清单默认取源目录里的 SHA256SUMS（S2 在准备机上生成的那份）
if [ -z "$MANIFEST" ]; then
  MANIFEST="$SRC/SHA256SUMS"
fi
[ -f "$MANIFEST" ] || {
  echo "[FATAL] 找不到清单 $MANIFEST" >&2
  echo "        在准备机跑：python deploy/offline/hash_tree.py manifest $SRC --out $SRC/SHA256SUMS" >&2
  exit 2
}

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
STAGE="$DEST.partial.$STAMP"
OLD="$DEST.rollback.$STAMP"
MOVED_OLD=0

restore_on_error() {
  rc=$?
  if [ "$MOVED_OLD" = "1" ] && [ -d "$OLD" ] && [ ! -d "$DEST" ]; then
    mv "$OLD" "$DEST" && echo "[RECOVER] 已把原目录恢复回 $DEST" >&2
  fi
  if [ -d "$STAGE" ]; then
    rm -rf "$STAGE"
  fi
  exit "$rc"
}
trap restore_on_error EXIT

echo "[1/5] 校验源目录（清单：$(basename "$MANIFEST")）"
if ! "$PY" "$HASH_TOOL" verify "$SRC" "$MANIFEST"; then
  echo "[FAIL] 源目录与清单不一致 → 不落盘（这是「装了一半」唯一有效的预防）" >&2
  exit 3
fi

TREE="$("$PY" "$HASH_TOOL" fingerprint "$SRC")"
MAN_SHA="$(sha256sum "$MANIFEST" 2>/dev/null | cut -d' ' -f1 || true)"
if [ -z "$MAN_SHA" ]; then
  MAN_SHA="$("$PY" -c 'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$MANIFEST")"
fi

if [ "$DRY_RUN" = "1" ]; then
  echo "[2/5] --dry-run：不落盘（dry run, nothing written）"
  echo "      source=$SRC"
  echo "      dest=$DEST"
  echo "      tree_sha256=$TREE"
  echo "      manifest_sha256=$MAN_SHA"
  if [ -d "$DEST" ]; then
    echo "      note=目标已存在，真跑需要 --force（旧目录会保留为 .rollback.<时间>）"
  fi
  trap - EXIT
  exit 0
fi

if [ -d "$DEST" ] && [ "$FORCE" != "1" ]; then
  echo "[FATAL] 目标已存在：$DEST（要覆盖请加 --force）" >&2
  exit 2
fi

echo "[2/5] 复制到暂存目录 $STAGE"
cp -a "$SRC"/. "$STAGE" 2>/dev/null || {
  # cp -a 在部分容器里不可用，退回普通递归复制
  mkdir -p "$STAGE"
  cp -R "$SRC"/. "$STAGE"/
}
rm -f "$STAGE/SHA256SUMS" 2>/dev/null || true   # 清单是元数据，不随权重落生产目录

echo "[3/5] 校验落盘结果"
if ! "$PY" "$HASH_TOOL" verify "$STAGE" "$MANIFEST"; then
  echo "[FAIL] 落盘后的字节与源不一致（介质错误的典型表现）→ 目标目录未改动" >&2
  exit 4
fi

echo "[4/5] 切换目录"
if [ -d "$DEST" ]; then
  mv "$DEST" "$OLD"
  MOVED_OLD=1
  echo "      旧目录已保留：$OLD"
fi
if ! mv "$STAGE" "$DEST"; then
  echo "[FAIL] 切换失败，正在回滚" >&2
  exit 5
fi

# 只读防改动（Windows/MSYS 上 chmod 基本无效，提示但不失败）
chmod -R a-w "$DEST" 2>/dev/null || echo "[NOTE] 当前文件系统忽略 chmod，请用 ACL/挂载只读代替"

echo "[5/5] 写导入记录"
RECORD_DIR="${RECORD_DIR:-$HERE/records}"
mkdir -p "$RECORD_DIR"
RECORD="$RECORD_DIR/import-$STAMP.json"
"$PY" - "$RECORD" "$SRC" "$DEST" "$TREE" "$MAN_SHA" <<'PY'
import json, os, sys, datetime
record, src, dest, tree, man = sys.argv[1:6]
files = 0; size = 0
for root, _dirs, names in os.walk(dest):
    for name in names:
        files += 1
        size += os.path.getsize(os.path.join(root, name))
payload = {
    "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    "operator": os.environ.get("SUDO_USER") or os.environ.get("USER") or os.environ.get("USERNAME") or "unknown",
    "source": src,
    "dest": dest,
    "files": files,
    "bytes": size,
    "tree_sha256": tree,
    "manifest_sha256": man,
    "status": "ok",
}
with open(record, "w", encoding="utf-8", newline="\n") as handle:
    json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
    handle.write("\n")
print(f"[OK] 记录 → {record}")
print(f"     {files} 个文件 / {size / 1e9:.2f} GB / 树指纹 {tree[:16]}…")
PY

trap - EXIT
if [ -d "$OLD" ]; then
  echo "[NOTE] 旧目录未被删除：$OLD（确认服务起来后自行清理）"
fi
echo "[DONE] 导入完成：$DEST"
