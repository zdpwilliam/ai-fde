# 部署手册（单机演示 → 多机）

本手册讲两件事：**怎么把现在这套东西跑起来**（单机），以及**多机部署时哪些一致性是配置保证的、哪些是运维保证的**（多机）。

第二件事才是重点。单机怎么跑，README 的「快速开始」已经够了；多机时最容易出的事不是「起不来」，而是**看起来全都在正常跑，实际已经在各记各的账**。

---

## 0. 拓扑速览

### 单机演示（当前默认）

```text
┌────────────── 一台机器 ──────────────┐
│  gateway (uvicorn, 1 worker)          │
│    ├─ 内存审计后端（默认）或 PG       │
│    ├─ 进程内限流账本（默认）或 Redis  │
│    └─ 本地待补台账 .spool/            │
│  vllm (docker)                        │
│  postgres / redis (docker, 可选)      │
└────────────────────────────────────────┘
```

这套能演示全部链路，但**多副本一起来就不成立**：进程内限流账本每进程各一本（README 缺口 10），内存审计后端进程一重启就丢。

### 多机（生产形态）

```text
┌── 网关机 A ──┐   ┌── 网关机 B ──┐          ┌── 存储机 ──┐
│ gateway      │   │ gateway      │          │ postgres   │
│ 副本 1       │   │ 副本 2       │          │ redis      │
│              │   │              │          │            │
│ 本地待补台账 │   │ 本地待补台账 │          │ 共享账本   │
│ 本地锁目录   │   │ 本地锁目录   │          │ 哈希链     │
└──────┬───────┘   └──────┬───────┘          └─────▲──────┘
       │                  │                        │
       └──────────────────┴──── PG_DSN / REDIS_URL ┘
                  （两个副本必须完全一致）
```

关键点：**网关之间不通信**。副本之间的一致性全部经由存储层（PG 事务 + advisory lock、Redis Stream 单消费者、Redis 共享限流账本）。这带来两个后果：

1. 副本可以水平扩（限流与审计都不再是单进程瓶颈）。
2. **但副本之间的「谁先谁后」不再有全局顺序**（README 缺口 24）。

---

## 1. 多机部署步骤

### 1.1 存储机

```bash
# 在存储机上（宿主机需已启动 Docker）
cd /path/to/ai-fde
export PG_PASSWORD='<强口令>'
export REDIS_PASSWORD='<强口令>'
docker compose -f deploy/docker-compose.storage.yml up -d
```

两个口令**必填**：compose 文件里写成 `${PG_PASSWORD:?...}` / `${REDIS_PASSWORD:?...}`，不设直接拒绝启动。这是刻意的——共享账本若用弱口令或无口令，等于把限流阈值与审计队列暴露给整个内网，任何人都能绕过限流或往队列里灌垃圾。

启动后确认健康：

```bash
docker compose -f deploy/docker-compose.storage.yml ps
# postgres 与 redis 都应显示 healthy
```

### 1.2 网关机

每个网关副本都要配：

```bash
export PG_DSN='postgresql://lab:<PG_PASSWORD>@<存储机内网IP>:5432/lab'
export REDIS_URL='redis://:<REDIS_PASSWORD>@<存储机内网IP>:6379/0'

# 待补台账的数据目录：可以放共享盘
export AUDIT_SPOOL_DIR='/mnt/shared/audit-spool'
# 但补录锁目录必须留在本机本地盘（见 §2.3）
export AUDIT_SPOOL_LOCK_DIR='/var/lib/ai-fde/locks'
```

启动（每台网关机各一份）：

```bash
.venv/Scripts/python.exe -m uvicorn gateway.main:app --host 0.0.0.0 --port 8080 --workers 4
```

审计补链 worker **只在一个副本上跑**（README 缺口 16：worker 是单消费者，这是保序的前提）：

```bash
.venv/Scripts/python.exe scripts/audit_worker.py --interval 30
```

---

## 1.3 Windows 上跑网关（本地验收）

Linux 上直接 `uvicorn gateway.main:app` 没问题；Windows 上不行——Python 3.8+ 默认
`ProactorEventLoop`，psycopg 的异步驱动明确拒绝在它上面跑，症状是**静默降级**：

```
error connecting in 'pool-1': Psycopg cannot use the 'ProactorEventLoop' to run in async mode.
X-Gateway-Audit-Id: 0        # 返回 200，但账进了 Redis 队列，PG 表一行不涨
```

所以每个进程入口在跑 asyncio 前都要切 Selector（`gateway/runtime.py`）：

```bash
bash scripts/serve.sh                      # 网关（Windows/macOS/Linux 都可用）
.venv/Scripts/python.exe scripts/audit_worker.py --once --url redis://127.0.0.1:6379/0
```

`scripts/serve.sh` 只是薄壳：它调 `scripts/serve.py`（切策略 + `uvicorn.run`）。
`audit_worker.py` / `audit_replay.py` / `audit_export.py` 三个入口已各自在 `main()`
里调 `use_selector_loop_if_windows()`，在 Linux 上是 no-op。

**验收判据**：一次 chat 之后 `X-Gateway-Audit-Id` 必须是非 0 的整数；若为 0，
先看网关日志有没有上面那行 Proactor 报错，再看 `XLEN audit:pending` 是否在涨。

## 2. 硬要求清单（违反哪条，坏在哪）

### 2.1 所有副本的 `PG_DSN` 必须指向同一个 PG

| | |
|---|---|
| **为什么** | 台账是一条哈希链，每行的 `prev_hash` 依赖前一行。写进两个不同的库，就得到两条互不相干的链——验链各自都「通过」，但合并后无从证明顺序与完整性。 |
| **违反的征兆** | `GET /v1/audit/verify` 在不同副本上返回不同的 `last_id`；导出件与页接口对不上。 |
| **怎么查** | 在每个副本上跑一次 `scripts/audit_verify.py`，比对 `last_id` 与 `ok`。 |

### 2.2 所有副本的 `REDIS_URL` 必须指向同一个 Redis

| | |
|---|---|
| **为什么** | 共享限流账本靠 Redis 的 `HINCRBY` 计数。各自连各自的 Redis，等于每副本一本账，实际可用阈值被放大 N 倍——**限流看着在生效，其实拦不住**，而且这个偏差只在压力大时才显形。 |
| **违反的征兆** | 压测时 429 出现得比阈值预期晚 N 倍；`X-Gateway-RateLimit-Remaining` 在不同副本上对不上。 |
| **怎么查** | 对同一主体连续打两个副本，比对响应头里的剩余额度。 |

### 2.3 `AUDIT_SPOOL_LOCK_DIR` 必须在**本机本地盘**

| | |
|---|---|
| **为什么** | 补录的排他性靠 `O_CREAT\|O_EXCL` 的原子性，而这个语义**只有本地文件系统有保证**。网络盘（SMB/NFS）上的 `O_EXCL` 可能「先报成功再覆盖」，两个补录者会同时拿到锁 → 同一条记录被插两次 → 链分叉。 |
| **注意** | `AUDIT_SPOOL_DIR`（数据目录）**可以**放共享盘；只有锁目录不行。这是 E21 把两者拆开的原因。 |
| **锁名怎么定的** | 按待补目录**绝对路径的 sha256 前 16 位**派生（`gateway/audit/spool.py` 的 `_lock_key`）。同一目录的多个实例天然共用一把锁，不同目录互不干扰。 |
| **锁目录不可用时** | 本轮补录**跳过**并在报告里写明原因，绝不「没锁也补」。降级写账不受影响（待补数据照写）。 |

### 2.4 补链 worker 只跑一个

| | |
|---|---|
| **为什么** | 两个 worker 同时算 `prev_hash` 会写出分叉的链——链还在，但已经不能证明任何东西。 |
| **补充** | PG 侧的 `pg_advisory_xact_lock` + `request_id` 唯一索引保证不会插重复行；但**两台机器的补录顺序在彼此之间不确定**，台账的时序不是全局单调的（行自带 `ts` 与 `id`，排序仍可复原）。 |

### 2.5 各副本本地时钟要同步

| | |
|---|---|
| **为什么** | 共享限流账本按「最近 60 个 1 秒分桶」判定，依赖各副本自己的时钟。漂移会让窗口边界算错，幅度等于漂移量。 |
| **怎么查** | `chronyc tracking` / `timedatectl`，偏差建议 < 1s。NTP 断了要有人管——这是运维责任，不是配置责任。 |

---

## 3. 故障域与降级路径

| 组件挂掉 | 系统表现 | 依据 |
|---|---|---|
| PG 不可用 | 审计写入降级到本地待补台账（数据仍算留痕），恢复后按序补录；链不丢 | E12 / E16 |
| Redis 不可用 | 审计降级到本地待补台账；**限流 fail-open**（放行并告警）——限流是保护层，审计才是不可省那层 | E20 |
| 网关机挂一台 | 流量切到另一台；限流账本与审计台账都在共享层，额度与账目不丢 | E19 / E20 |
| 存储机挂 | 审计降级到各网关机的本地待补；限流 fail-open；模型推理本身照常 | E12 / E20 |
| 上游模型挂 | 502，不切换（E14 决议：失败不切，避免在同一故障上再试一次） | E14 |

> **降级不等于「没出事」**：fail-open 的窗口期内限流确实没生效，这段时间的请求量不受限流保护。审计侧的降级反而是安全的——「先落本地、恢复后补录」，账目一条不丢。

---

## 4. 部署后核对清单

在**每个**网关副本上跑一遍，结果应当一致：

```bash
# 1) 台账能验通，且链尾 id 一致
.venv/Scripts/python.exe scripts/audit_verify.py

# 2) 共享限流账本确实是共享的（两个副本应看到同一本账）
#    对同一主体打两个副本，比对响应头 X-Gateway-RateLimit-Remaining

# 3) 锁目录在本地盘，不在共享存储上
echo "$AUDIT_SPOOL_LOCK_DIR"
#    Windows: net use | findstr <共享路径>     应无匹配

# 4) 时钟偏差
timedatectl show -p NTPSynchronized
```

再确认端到端链路（`scripts/demo.sh` 的十四个场景在单机跑；多机下重点看审计场景与验链）：

```bash
bash scripts/demo.sh
```

---

## 5. 与其它文档的关系

- `docs/README.md` 的「已知缺口」清单是**逐条的事实陈述**；本手册讲**怎么部署才能不踩这些坑**。
- `docs/00-decisions.md` 的 E12/E16/E19/E20/E21 是对应决策的台账。
- `docs/02-compliance-lab.md` §4 是合规链路的机制说明。
- `deploy/docker-compose.yml` 是单机/演示编排（含 vLLM 与监控）；`deploy/docker-compose.storage.yml` 是**存储机单独编排**（只有 PG 与 Redis，带强制口令）。
