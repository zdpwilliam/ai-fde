#!/usr/bin/env bash
# 交付前自检。不依赖 make / pytest，可在 Windows MSYS bash 直接跑。
# 与 Makefile 的 verify 目标共用本脚本（单一来源）。
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

fail=0
note() { printf '  \033[36m%s\033[0m %s\n' "$1" "$2"; }
ok()   { printf '  \033[32mOK\033[0m   %s\n' "$1"; }
bad()  { printf '  \033[31mFAIL\033[0m %s\n' "$1"; fail=1; }

echo "[1] 决策台账"
if [ -f docs/00-decisions.md ]; then
  n=$(grep -cE '^\| (A|B|C|D|E|F|G)[0-9]' docs/00-decisions.md || echo 0)
  if [ "$n" -ge 53 ]; then ok "台账 $n 条（≥53）"; else bad "台账仅 $n 条，应 ≥53"; fi
else
  bad "缺少 docs/00-decisions.md"
fi

echo "[2] 目录骨架"
for d in bench/client bench/profiles bench/matrix bench/results \
         gateway/auth gateway/rbac gateway/audit gateway/filter gateway/router \
         deploy/prometheus deploy/grafana deploy/offline deploy/helm deploy/pg deploy/vllm deploy/dcgm \
         analysis tests docs/03-compliance docs/04-sop; do
  [ -d "$d" ] || bad "缺少目录 $d"
done
[ "$fail" -eq 0 ] && ok "全部目录存在"

echo "[3] 环境文件"
if [ -f .env.example ]; then
  RATE_KEYS=""
  for ep in AUTH MODELS CHAT AUDIT AUDIT_VERIFY; do
    RATE_KEYS="$RATE_KEYS RATE_LIMIT_${ep}_REQ_PER_MIN RATE_LIMIT_${ep}_TOKENS_PER_MIN"
  done
  for k in VLLM_MODEL VLLM_BASE_URL A100_HOURLY_PRICE VENDOR_API_PRICE_IN VENDOR_API_PRICE_OUT \
           PG_DSN JWT_SECRET FULL_AUDIT_TEXT FALLBACK_TOKEN_THRESHOLD BF16_BASE_URL \
           FILTER_MODEL_ENABLED STREAM_FLUSH_EVERY API_KEYS $RATE_KEYS \
           AUDIT_SPOOL_DIR AUDIT_SPOOL_LOCK_DIR AUDIT_SPOOL_MAX_BYTES AUDIT_SPOOL_MAX_ATTEMPTS AUDIT_SPOOL_REPLAY_SECONDS \
           AUDIT_QUEUE_URL AUDIT_QUEUE_STREAM AUDIT_QUEUE_MAXLEN AUDIT_QUEUE_TIMEOUT_MS \
           AUDIT_QUEUE_FILE_QUOTA \
           BILLING_PRICE_IN_MICROS_PER_MTOK BILLING_PRICE_OUT_MICROS_PER_MTOK \
           BILLING_MICROS_PER_YUAN RATE_LIMIT_USAGE_REQ_PER_MIN RATE_LIMIT_USAGE_TOKENS_PER_MIN \
           ROUTE_WEIGHTS PG_POOL_MIN PG_POOL_MAX \
           PG_CONNECT_TIMEOUT_MS PG_STATEMENT_TIMEOUT_MS REDIS_URL \
           AI_FDE_RUN_DB_INTEGRATION AI_FDE_TEST_PG_DSN AI_FDE_TEST_REDIS_URL; do
    grep -q "^${k}=" .env.example || bad ".env.example 缺少键 $k"
  done
  ok ".env.example 键齐全（含限流十二键、降级四键、队列五键、计费三键、灰度一键、PG 池四键与共享账本一键）"
else
  bad "缺少 .env.example"
fi
if [ -f .env ]; then
  [ -f .gitignore ] && grep -qxF '.env' .gitignore 2>/dev/null && ok ".env 已被忽略" || note WARN ".env 未被 .gitignore 忽略"
fi

echo "[4] 台账与实现的一致性（回退阈值与上游地址）"
if [ -f .env.example ]; then
  thr=$(grep '^FALLBACK_TOKEN_THRESHOLD=' .env.example | cut -d= -f2)
  [ "$thr" = "8192" ] && ok "回退阈值 8192 与 B5 决议一致" || bad "回退阈值 $thr，与 B5 的 8192 不一致"
  # 写在 .env.example 里不算数：没人读的配置项等于没有（E10 之前这两个键就是这样）
  grep -q 'FALLBACK_TOKEN_THRESHOLD' gateway/main.py \
    && ok "回退阈值在装配期被读取" \
    || bad "FALLBACK_TOKEN_THRESHOLD 无人读取，改环境变量不会生效"
  grep -q 'BF16_BASE_URL' gateway/main.py \
    && ok "BF16_BASE_URL 在装配期被读取" \
    || bad "BF16_BASE_URL 无人读取，配了也走不到第二台上游"
  grep -q 'ROUTE_WEIGHTS' gateway/main.py \
    && ok "ROUTE_WEIGHTS 在装配期被读取" \
    || bad "ROUTE_WEIGHTS 无人读取，改比例不会生效"
  # E19：PG_DSN 不再是「只写在 .env 里的装饰」，装配期必须真的建后端
  grep -q 'PG_DSN' gateway/main.py \
    && ok "PG_DSN 在装配期被读取" \
    || bad "PG_DSN 无人读取，配了也还是内存后端"
  grep -q 'REDIS_URL' gateway/main.py \
    && ok "REDIS_URL 在装配期被读取" \
    || bad "REDIS_URL 无人读取，配了也还是各进程各记一本"
  if [ -f gateway/limit/redis_limiter.py ]; then
    ok "共享限流账本实现存在"
    # 凭据号必须贯穿「判定产出 → 退补消费」两端，否则退补会退到别人的格子里
    grep -q 'charge_id' gateway/limit/limiter.py \
      && grep -q 'charge_id' gateway/limit/redis_limiter.py \
      && grep -q 'charge' gateway/main.py \
      && ok "凭据号贯穿协议、共享账本与退补调用点" \
      || bad "凭据号没贯穿：判定产出的 charge_id 没被退补用上"
  else
    bad "缺少 gateway/limit/redis_limiter.py（共享限流账本未实现）"
  fi
  if [ -f gateway/audit/pg.py ]; then
    ok "PG 后端实现存在"
    # 列白名单与建表脚本必须对得上：少一列就是运行期 DataError
    for col in tokens_source cost_micros prompt_text output_text prev_hash row_hash; do
      grep -q "\"$col\"" gateway/audit/pg.py \
        && grep -q "\b$col\b" deploy/pg/init/01-audit.sql \
        || bad "列 $col 在 pg.py 与建表脚本之间对不上"
    done
    ok "PG 列白名单与建表脚本一致（抽查六列）"
  else
    bad "缺少 gateway/audit/pg.py（PG 后端未实现）"
  fi
fi

echo "[5] Python 语法与测试"
PYBIN=".venv/Scripts/python.exe"
if [ ! -x "$PYBIN" ]; then
  bad "缺少 $PYBIN（G1 决议：必须用 .venv，执行 uv venv .venv --python 3.12 && uv pip install --python $PYBIN -r requirements-dev.txt）"
elif command -v python >/dev/null 2>&1; then
  pyfiles=$(find bench gateway analysis tests -name '*.py' 2>/dev/null | wc -l | tr -d ' ')
  if [ "$pyfiles" -gt 0 ]; then
    if python -m compileall -q bench gateway analysis tests >/dev/null 2>&1; then
      ok "$pyfiles 个 py 文件编译通过（系统 3.14 语法检查）"
    else
      bad "python compileall 失败"
    fi
    crlf=$(grep -rlI $'\r' scripts/*.sh 2>/dev/null || true)
    if [ -z "$crlf" ]; then
      ok "scripts/*.sh 行尾均为 LF"
    else
      bad "以下脚本含 CR（bash 会直接 syntax error，改完用 sed -i 's/\r$//' 过一遍）：$crlf"
    fi
  else
    note SKIP "尚无 py 文件"
  fi
  if "$PYBIN" -c 'import pytest' >/dev/null 2>&1; then
    ok "pytest $("$PYBIN" -c 'import pytest;print(pytest.__version__)')"
  else
    bad "../../$PYBIN 缺 pytest"
  fi
  if [ -d tests ] && [ -n "$(find tests -name 'test_*.py' 2>/dev/null)" ]; then
    if "$PYBIN" -m pytest -q --color=no tests >/dev/null 2>&1; then
      ok "单元测试通过"
    else
      bad "单元测试失败（运行 $PYBIN -m pytest tests 查看）"
    fi
  else
    note SKIP "tests 下暂无 test_*.py（T2 起补齐）"
  fi
else
  note WARN "python 不在 PATH"
fi

echo "[6] 交付物完整性"
missing=0
for f in docs/01-infer-engine-lab.md docs/02-compliance-lab.md docs/README.md \
         docs/03-compliance/等保2.0-差距表.md \
         docs/03-compliance/算法与模型备案清单.md \
         docs/04-sop/离线模型导入SOP.md docs/03-compliance/no-egress.md docs/04-sop/fault-audit-down.md docs/04-sop/fault-kv-exhaust.md \
         docs/03-compliance/等保2.0-差距表.xlsx tools/build_gap_table.py docs/07-方案书.md docs/08-实验报告.md docs/09-red-team.md \
         docs/10-架构设计.md docs/figures/architecture-overview.png scripts/serve.sh scripts/serve.py gateway/runtime.py docs/figures/request-lifecycle.png docs/figures/audit-durability.png \
         tools/render_architecture.py scripts/architecture.sh \
         bench/run.py bench/grid_config.py bench/matrix/grid.yaml bench/run_grid.py \
         bench/probe.py bench/run_prefix.py bench/profiles/reuse.py bench/run_bf16.py analysis/summarize.py \
         analysis/cost_model.py analysis/report.py analysis/plots.py analysis/summarize.py gateway/main.py \
         scripts/bench.sh scripts/grid.sh scripts/plots.sh scripts/prefix.sh scripts/bf16.sh scripts/anchor.sh scripts/netcheck.sh \
         scripts/report.sh scripts/demo.sh \
         tools/fake_upstream.py tools/demo_flow.py \
         scripts/audit_export.py scripts/audit_verify.py \
         docs/06-deployment.md \
         deploy/docker-compose.yml deploy/compose.bf16.yml deploy/offline/import.sh deploy/offline/hash_tree.py deploy/docker-compose.storage.yml \
         deploy/pg/init/01-audit.sql requirements.txt AGENTS.md; do
  if [ ! -f "$f" ]; then bad "缺少交付物 $f"; missing=1; fi
done
[ "$missing" -eq 0 ] && ok "手册、合规材料、SOP、CLI、脚本、compose、建库脚本齐全"

# 测试数门槛：低于 400 通常意味着有人删测试来「让 CI 变绿」
if [ -x "$PYBIN" ]; then
  total=$("$PYBIN" -m pytest -q --color=no tests 2>/dev/null \
    | grep -oE '[0-9]+ passed' | grep -oE '[0-9]+' | head -1)
  if [ -n "${total:-}" ] && [ "$total" -ge 630 ]; then
    ok "测试 $total 项（≥630）"
  else
    bad "测试仅 ${total:-0} 项，应 ≥630"
  fi
fi

echo "[7] 契约快照一致"
if [ -x "$PYBIN" ]; then
  if out=$("$PYBIN" -m tests.make_contract_snapshot --check 2>&1); then
    ok "$(printf '%s' "$out" | tail -1)"
  else
    printf '%s\n' "$out" | head -20
    bad "契约快照漂移：响应形状变了，先看 diff 再决定是否重新生成"
  fi
else
  note SKIP "缺少 $PYBIN"
fi

echo "[8] 文档与代码一致"
# AGENTS.md 是 config.yaml 的 context: 与 schema 共同指向的项目特化约束入口——
# 它缺了，生成子代理与架构审查子代理就拿不到「技术栈 / 质量门 / 坑位」这层项目事实。
if [ -f AGENTS.md ]; then
  ok "AGENTS.md 在位（项目特化约束入口）"
  miss=""
  for anchor in "G1" "verify.sh" "demo.sh" "AI_FDE_TEST_" "WindowsSelectorEventLoopPolicy" "_holdback_len"; do
    grep -q -- "$anchor" AGENTS.md || miss="$miss $anchor"
  done
  if [ -z "$miss" ]; then
    ok "AGENTS.md 覆盖关键锚点（命令入口 / 测试隔离 / 平台坑位 / 流式过滤）"
  else
    bad "AGENTS.md 缺少关键锚点：$miss"
  fi
else
  bad "缺少 AGENTS.md（config.yaml 的 context: 与 schema 都指向它）"
fi

DOC_GAPS_EXPECTED=31
gap_block=$(sed -n '/^## 已知缺口/,/^## /p' docs/README.md)
gaps=$(printf '%s\n' "$gap_block" | grep -cE '^[0-9]+\. ')
if [ "$gaps" -eq "$DOC_GAPS_EXPECTED" ]; then
  ok "README 已知缺口 $gaps 条（= $DOC_GAPS_EXPECTED）"
else
  bad "README 已知缺口 $gaps 条，脚本期望 $DOC_GAPS_EXPECTED（改了清单就同步 DOC_GAPS_EXPECTED）"
fi
numbers=$(printf '%s\n' "$gap_block" | grep -oE '^[0-9]+\.' | tr -d '.' | tr '\n' ' ')
expected=$(seq 1 "$gaps" | tr '\n' ' ')
if [ "$numbers" = "$expected" ]; then
  ok "缺口编号连续 1..$gaps"
else
  bad "缺口编号不连续：$numbers"
fi
if grep -qE '^\| E10 \|' docs/00-decisions.md; then
  ok "台账含 E10（对外契约以 OpenAI 为准）"
else
  bad "台账缺 E10 行"
fi
if grep -qE '^\| E13 \|' docs/00-decisions.md; then
  ok "台账含 E13（用量口径标注来源）"
else
  bad "台账缺 E13 行"
fi
if grep -qE '^\| E19 \|' docs/00-decisions.md; then
  ok "台账含 E19（审计介质换成 PG）"
else
  bad "台账缺 E19 行"
fi
if grep -qE '^\| E20 \|' docs/00-decisions.md; then
  ok "台账含 E20（限流账本跨副本共享）"
else
  bad "台账缺 E20 行"
fi
if grep -qE '^\| E21 \|' docs/00-decisions.md; then
  ok "台账含 E21（补录锁与数据分离）"
else
  bad "台账缺 E21 行"
fi
# E21：锁必须在本地盘，数据可以上共享盘——写成文档不算数，代码得真的分开
if grep -q 'AUDIT_SPOOL_LOCK_DIR' gateway/main.py \
  && grep -q 'lock_dir' gateway/audit/spool.py \
  && grep -q 'AUDIT_SPOOL_LOCK_DIR' scripts/audit_replay.py \
  && grep -q 'AUDIT_SPOOL_LOCK_DIR' scripts/audit_worker.py; then
  ok "补录锁目录独立配置（装配期 + 脚本 + 存储实现三处贯通）"
else
  bad "AUDIT_SPOOL_LOCK_DIR 未贯通：改了环境变量不会生效，或锁又回到了数据目录里"
fi
if grep -qE '^\| E18 \|' docs/00-decisions.md; then
  ok "台账含 E18（灰度分流的规则优先与降级）"
else
  bad "台账缺 E18 行"
fi
if grep -qE '^\| E17 \|' docs/00-decisions.md; then
  ok "台账含 E17（计费结算与单价快照）"
else
  bad "台账缺 E17 行"
fi
if grep -q 'cost_micros' gateway/audit/store.py && grep -q 'cost_micros' deploy/pg/init/01-audit.sql; then
  ok "计费四列同写入库路径与建表脚本"
else
  bad "cost_micros 未同时出现在 store.py 与建表脚本"
fi
if grep -q 'BILLING_COLUMNS' gateway/audit/chain.py && grep -q 'cost_micros' scripts/audit_verify.py; then
  ok "计费列排除集在 chain.py 与验链脚本里一致"
else
  bad "计费列排除集未同步到 scripts/audit_verify.py"
fi
if grep -qE '^\| E16 \|' docs/00-decisions.md; then
  ok "台账含 E16（审计待补三级容器）"
else
  bad "台账缺 E16 行"
fi
if [ -f scripts/audit_worker.py ] && grep -q 'pending' gateway/audit/store.py; then
  ok "worker 脚本存在，且 pending 走合并计数"
else
  bad "缺 scripts/audit_worker.py 或 pending 合并路径"
fi
if grep -q 'request_id_uniq' deploy/pg/init/01-audit.sql; then
  ok "重投幂等有唯一索引兜底"
else
  bad "建表脚本缺 request_id 唯一索引"
fi
if grep -q 'tokens_source' gateway/audit/store.py && grep -q 'tokens_source' deploy/pg/init/01-audit.sql; then
  ok "用量来源同时出现在写入路径与建表脚本"
else
  bad "tokens_source 未同时出现在 gateway/audit/store.py 与 deploy/pg/init/01-audit.sql"
fi
if grep -q 'tokens_out' gateway/audit/store.py && grep -q 'tokens_out' deploy/pg/init/01-audit.sql; then
  ok "输出用量同写入库路径与建表脚本"
else
  bad "tokens_out 未同时落库与建表"
fi
if grep -q '仍是字符粗估' docs/README.md; then
  bad "文档仍在声称用量一律为估算（缺口 6 应已改写）"
else
  ok "文档不再声称用量一律是估算"
fi
if grep -qE '^\| 2026-12-02 \| (E10|E6) \|' docs/00-decisions.md; then
  ok "变更记录含本次改动的日期与决策号"
else
  bad "变更记录缺本次改动的留痕（日期 + 决策号）"
fi

# 验链脚本必须只依赖标准库：一旦它 import 了项目里的模块，「独立复算」就只剩形式
if [ -f scripts/audit_verify.py ]; then
  foreign=$(grep -E '^(import|from) ' scripts/audit_verify.py \
    | grep -vE '^(import (hashlib|json|sys|argparse|typing|os))$|^from (typing|__future__) import ' || true)
  if [ -z "$foreign" ]; then
    ok "audit_verify.py 只依赖标准库（可整份交给第三方）"
  else
    bad "audit_verify.py 引入了非标准库依赖：$foreign"
  fi
fi

echo "[9] spec 形状（openspec validate --strict）"
# 优先用官方 CLI；没装 CLI 时退回本地兜底脚本（同一口径的两套实现）。
if command -v openspec >/dev/null 2>&1; then
  if out=$(openspec validate --all --strict 2>&1); then
    ok "openspec validate --all --strict：$(printf '%s' "$out" | grep -E '^Totals:' | tail -1)"
  else
    printf '%s\n' "$out" | grep -E '^(✗|Totals:)' | head -20
    bad "openspec validate --strict 不通过（base spec 结构不合规）"
  fi
  if out=$(openspec schema validate spec-driven-standard 2>&1); then
    ok "openspec schema validate：spec-driven-standard 结构合法"
  else
    printf '%s\n' "$out" | head -10
    bad "openspec schema validate 不通过"
  fi
  # 归档后残留的 delta 标题（## ADDED Requirements 等）会被 CLI 判成缺 Requirements 段。
  leftover=$(grep -rlE '^## (ADDED|MODIFIED|REMOVED) Requirements' openspec/specs/*/spec.md 2>/dev/null || true)
  if [ -z "$leftover" ]; then
    ok "base spec 无 delta 标题残留"
  else
    bad "base spec 仍带 delta 标题：$(printf '%s' "$leftover" | tr '\n' ' ')"
  fi
  tbd=$(grep -rlE '^TBD|TBD - created by archiving' openspec/specs/*/spec.md 2>/dev/null || true)
  if [ -z "$tbd" ]; then
    ok "base spec 无 Purpose 占位残留"
  else
    bad "base spec 仍有 Purpose 占位：$(printf '%s' "$tbd" | tr '\n' ' ')"
  fi
elif [ -x "$PYBIN" ]; then
  note SKIP "未安装 openspec CLI，改用本地兜底脚本"
  if out=$("$PYBIN" scripts/check_spec.py 2>&1); then
    ok "$(printf '%s' "$out" | tail -1)"
  else
    printf '%s\n' "$out" | head -20
    bad "spec 形状不合规：每条 requirement 要含 MUST/SHALL、至少一个 Scenario、正文 ≤500 字符"
  fi
else
  note SKIP "既没有 openspec CLI 也没有 $PYBIN"
fi

echo "[10] 降级留痕形状"
[ -f gateway/audit/spool.py ] && grep -q 'class AuditSpool' gateway/audit/spool.py \
  && ok "AuditSpool 已落地（gateway/audit/spool.py）" \
  || bad "缺少 gateway/audit/spool.py 或其中没有 AuditSpool"
grep -q '"pending"' gateway/main.py \
  && ok "验链响应含 pending 字段" \
  || bad "验链响应缺少 pending 字段（docs/00-decisions.md E12）"
grep -q 'scripts/audit_replay.py' docs/README.md \
  && ok "README 记录了补录入口" \
  || bad "README 未记录 scripts/audit_replay.py"
# 存储机编排必须强制口令：共享账本用弱口令/无口令 = 限流阈值与审计队列裸奔
if grep -q 'REDIS_PASSWORD:?' deploy/docker-compose.storage.yml \
  && grep -q 'PG_PASSWORD:?' deploy/docker-compose.storage.yml; then
  ok "存储机编排强制口令（PG 与 Redis 均无默认值）"
else
  bad "存储机编排的 PG/Redis 口令不是必填：共享账本不能带默认口令上线"
fi
# 多机硬要求要落成文档：五个一致性条件各占一行
for req in 'AUDIT_SPOOL_LOCK_DIR' 'REDIS_URL' 'PG_DSN' 'worker' '时钟'; do
  grep -q "$req" docs/06-deployment.md \
    || bad "docs/06-deployment.md 缺少硬要求条目：$req"
done
ok "部署手册覆盖五条多机硬要求"

# 测试隔离：部署用的地址变量必须对单测不可见，否则单测会静默连真库
if grep -q 'AI_FDE_TEST_PG_DSN' tests/conftest.py \
  && grep -q 'AI_FDE_TEST_REDIS_URL' tests/conftest.py \
  && grep -q 'AI_FDE_RUN_DB_INTEGRATION' tests/conftest.py; then
  ok "单测与部署环境隔离（部署变量搬到 AI_FDE_TEST_* 后再删除）"
else
  bad "tests/conftest.py 未做环境隔离：单测会看到这台机器上配的 PG_DSN/REDIS_URL"
fi
# 真库集成测试必须存在且默认跳过（显式开关才跑）
if [ -f tests/test_audit_pg_integration.py ] \
  && [ -f tests/test_limit_redis_integration.py ] \
  && grep -q 'AI_FDE_RUN_DB_INTEGRATION' tests/test_audit_pg_integration.py \
  && grep -q 'AI_FDE_RUN_DB_INTEGRATION' tests/test_limit_redis_integration.py; then
  ok "真库集成测试在位（PG / Redis，默认跳过）"
else
  bad "缺少真库集成测试，或它没有显式开关（默认必须不连真库）"
fi

echo
if [ "$fail" -eq 0 ]; then echo "verify OK"; else echo "verify FAILED"; fi
exit "$fail"
