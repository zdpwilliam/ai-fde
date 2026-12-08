#!/usr/bin/env bash
# 数据不出域：抓一次真实的连接列表，作为「无外网出口」的流量证据。
# 输出直接贴进 docs/02-compliance-lab.md 的证据表，别只写「已确认无外联」。
set -uo pipefail

OUT="${1:-deploy/netcheck.txt}"
mkdir -p "$(dirname "$OUT")"

{
  echo "# netcheck $(date -Is)"
  echo
  echo "## 1. 监听端口（应只有内网口）"
  ss -tlnp 2>/dev/null || netstat -tlnp 2>/dev/null || echo "(ss/netstat 不可用)"
  echo
  echo "## 2. 与推理端口的活动连接（应只有 RFC1918 源地址）"
  ss -tnp 2>/dev/null | grep -E ':(8000|8001|8080)\b' || echo "(无活动连接)"
  echo
  echo "## 3. 非内网目标连接（应为空）"
  if command -v ss >/dev/null 2>&1; then
    ss -tn state established 2>/dev/null \
      | awk 'NR>1 {print $5}' \
      | grep -vE '^(127\.|10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)' \
      || echo "(空：没有连到公网的会话)"
  else
    echo "(ss 不可用，跳过)"
  fi
  echo
  echo "## 4. 推理容器的环境变量（确认 HF_HUB_OFFLINE=1）"
  docker inspect llm-lab-vllm-7b-1 --format '{{range .Config.Env}}{{println .}}{{end}}' 2>/dev/null \
    | grep -E 'HF_|TRANSFORMERS_' || echo "(容器未运行)"
} | tee "$OUT"

echo
echo "已写入 $OUT —— 把第 3 节的「空」作为核心证据，第 1/2 节附在后面。"
