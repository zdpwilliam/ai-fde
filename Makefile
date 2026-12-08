# 双项目 Makefile（Linux / 容器侧入口）
#
# 主入口是 scripts/*.sh —— 见 G3 决议：逻辑只写在 sh 里，本文件的目标转调 sh。
# 用 .RECIPEPREFIX 代替 tab：Windows 编辑器常把 tab 转空格导致 make 报 "missing separator"。

.RECIPEPREFIX = >
SHELL := /bin/bash

.DEFAULT_GOAL := help

help: ## 列出所有目标
> @grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

verify: ## 交付前自检（台账/目录/env/语法/测试）
> bash scripts/verify.sh

up: ## 起底座（vllm/postgres/redis/prom/grafana/dcgm）
> bash scripts/up.sh

down: ## 停底座（保留卷）
> docker compose -f deploy/docker-compose.yml down

reset: ## 停底座并删卷（会丢审计数据）
> docker compose -f deploy/docker-compose.yml down -v

logs: ## 跟踪 vllm 日志
> docker compose -f deploy/docker-compose.yml logs -f vllm-awq

kernel-check: ## 确认 AWQ 走 marlin 且未 fallback（B6）
> bash scripts/kernel_check.sh

smoke: ## 冒烟：健康检查 + /metrics 三指标（G2）
> bash scripts/smoke.sh

bench: ## 单次压测：make bench PROFILE=realistic SLA=standard
> bash scripts/bench.sh $${PROFILE:+--profile $${PROFILE}} $${SLA:+--tier $${SLA}}

grid: ## 跑 2D 网格（12 组，阶梯扫描约 3h；加 DRY=1 只看预算）
> bash scripts/grid.sh $${DRY:+--dry-run}

architecture: ## 重绘架构三图（确定性，无随机数）
> bash scripts/architecture.sh $${OUT:+--out $${OUT}}

prefix: ## 跑前缀缓存三档
> bash scripts/prefix.sh $${REUSE:+--reuse $${REUSE}}

bf16: ## 跑 BF16 TP=2 对照（需双卡节点）
> bash scripts/bf16.sh $${QPS:+--qps $${QPS}} --sla $${SLA:-standard}

report: ## 生成图表与成本表
> bash scripts/report.sh
> bash scripts/plots.sh

test: ## 单元测试（不依赖 GPU 与网络）
> .venv/Scripts/python.exe -m pytest tests -q
