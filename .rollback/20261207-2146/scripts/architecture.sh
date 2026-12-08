#!/usr/bin/env bash
# 把系统架构渲染成图（确定性重绘，无随机数、无时间戳）。
#
# 三张图：
#   architecture-overview.png   分层总览（客户端 → 网关九步 → 上游 + 旁挂通道）
#   request-lifecycle.png       请求九步与「每步失败会变成什么」
#   audit-durability.png        审计三级降级 + 限流双账本
#
# 用法：bash scripts/architecture.sh [--out docs/figures]
# 依赖：matplotlib（在 requirements.txt 里）。容器里中文靠 fonts-noto-cjk（缺口 27）。
set -euo pipefail

cd "$(dirname "$0")/.."
PYBIN=".venv/Scripts/python.exe"
[ -x "$PYBIN" ] || PYBIN=".venv/bin/python"

if ! "$PYBIN" -c "import matplotlib" 2>/dev/null; then
  echo "[FATAL] 缺 matplotlib：uv pip install --python $PYBIN 'matplotlib>=3.9'" >&2
  exit 2
fi

exec "$PYBIN" tools/render_architecture.py "$@"
