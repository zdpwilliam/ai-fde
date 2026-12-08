# 故障注入 SOP · 审计台账不可写

## 这份 SOP 解决什么

**审计写不进去的时候，服务应该停下来，而不是继续答题。**

这是本项目最反直觉的一条：审计后端故障时，网关返回 503 而不是「先答完，回头再补账」。
理由是台账 E 段的那个不等式——漏掉的一问一答在合规视角不是「数据延迟」，是「这条服务不该发生」。
一旦允许「无账服务」，所有「全量留痕」的话都变成了空话，而且故障恢复后你无法知道缺了哪几条。

这份 SOP 让你能在**不碰真库**的前提下演练这条路径：怎么造故障、从哪几个面看出真的进了降级、
网关在每一级分别做了什么、恢复时要按什么顺序补账、以及怎么证明补回来的链没断。

## 三级降级链

`AuditLog.append()` 的写入顺序，**串行降级**（台账 D103），第一条走通就停：

| 级 | 介质 | 地址即开关 | 走通后 |
|---|---|---|---|
| 1 | 主库（PostgreSQL 或内存） | `PG_DSN` 非空即 PG（E19） | 行号 `id>0`，正常返回 |
| 2 | 待补队列（Redis Stream） | `AUDIT_QUEUE_URL` 非空即启用 | 行号 `id=0`，响应头审计号是 0 |
| 3 | 本地待补文件（`.spool`） | `AUDIT_SPOOL_DIR`，默认 `./.spool` | 行号 `id=0`，同上 |
| ✗ | 三级都不可用 | —— | 抛 `AuditWriteError` → **HTTP 503** |

> 串行降级的代价必须写在明处：投进队列后**不再**落本地文件。队列那一级丢消息时，
> 那条账就真的没了。这就是 `docs/README.md` 已知缺口里「待补不是不丢，是少丢」那条的物理含义。

## 触发步骤

### A · 只打主库（留在第 3 级）

```bash
# 停 PG（compose 里的存储机，或本地那台）
docker compose -f deploy/docker-compose.storage.yml stop postgres

# 留空队列，只让本地待补兜底
export AUDIT_QUEUE_URL=""
export AUDIT_SPOOL_DIR="./.spool-drill"
bash scripts/up.sh local
```

期望：请求仍 200，但响应头 `X-Gateway-Audit-Id: 0`，`./.spool-drill/audit-*.jsonl` 出现新行。

### B · 打穿三级（触发 503）

```bash
docker compose -f deploy/docker-compose.storage.yml stop postgres
export AUDIT_QUEUE_URL=""                       # 不配队列
export AUDIT_SPOOL_DIR="/nonexistent/ro"        # 目录不可建/不可写
bash scripts/up.sh local

curl -sS -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"model":"qwen32b-awq","messages":[{"role":"user","content":"你好"}]}' \
  http://127.0.0.1:8080/v1/chat/completions      # 期望 503
```

### C · 单测级复现（不需要任何服务）

`tests/test_gateway.py` 里的 `FailingAuditBackend` 就是这条路径的夹具：`insert()` 抛
`RuntimeError("connect to postgres failed")`，断言「请求转 503 且上游一次都没被调用」。
`tests/test_gateway_stream.py` 另有一条：开流审计失败 → 503 且**一帧都没发给客户端**。

## 可观测现象

| 面 | 看什么 | 怎么读 |
|---|---|---|
| 响应码 | 503 占比从 0 开始上升 | `curl -w '%{http_code}'` 采样，或压测行的 `error_rate` |
| 响应头 | `X-Gateway-Audit-Id: 0` | 非 0 = 已在链上；0 = 账还在外面（D56） |
| 错误体 | `{"error":{"code":"audit_unavailable","type":…,"message":"审计不可用，请求已中止（fail-closed）：…","param":null}}` | 四字段齐全；`message` 末尾带异常类型，据此判断是哪一级断了 |
| 待补目录 | `python scripts/audit_replay.py --status` | 条数、最早一条时间、占用字节 |
| 队列深度 | `python scripts/audit_worker.py --once` 的日志，或 `AUDIT_QUEUE_URL` 上 `XLEN` | 积压越大越可能被 `MAXLEN ~` 裁掉（D121） |
| worker 日志 | `投递队列失败，继续退回本地待补`（warning + 栈） | 队列那一级不可用，但请求没失败 |

## 网关行为（逐条，含为什么）

1. **先落账，后答题**。非流式在返回前置账；流式在**第一帧之前**先写 `chat.stream.open`，
   写不进去就 503，客户端一个字节都不会收到。
2. **降级不改变响应形状**。第 2/3 级成功时请求仍然 200，只是审计号变成 0——
   对外是成功，对内是欠账。客户端不需要知道我们用了哪级介质。
3. **4xx/5xx 路径用 `_audit_safe`**：本来就要返回错误时，审计再失败也不能把 401 变成 503。
   否则一次 PG 抖动会把所有鉴权失败伪装成「审计不可用」，排障方向直接跑偏。
4. **流式收流审计是补偿性**（台账 E9）：字节已经发出去了，收口那行写不进去只记日志、
   不改已经发出的状态码。断流时补记 `status=499`，且必须在独立任务里做——流的 `finally` 里
   不能 `await`，否则补记会随协程取消一起丢。
5. **限流与审计是两个独立前置**：`_throttle` 在过滤、审计、上游之前收过路费，
   所以审计降级期间**不会**多放流量进来——不能靠「后端坏了」绕过额度。

## 恢复步骤

顺序不能反：**先修介质 → 再补队列 → 再补文件 → 最后验链**。反过来的话，你会在一条断链上盖章。

```bash
# 1. 修主库
docker compose -f deploy/docker-compose.storage.yml up -d postgres
psql "$PG_DSN" -c 'select count(*), max(ts) from audit_log;'

# 2. 补队列（只跑一个副本：两个消费者会算出分叉链，D106）
.venv/Scripts/python.exe scripts/audit_worker.py --once --limit 200
.venv/Scripts/python.exe scripts/audit_worker.py --interval 5 --limit 200

# 3. 补本地待补（老账有 ts 保真，晚补不影响先后顺序）
.venv/Scripts/python.exe scripts/audit_replay.py --status
.venv/Scripts/python.exe scripts/audit_replay.py --replay --limit 200

# 4. 证明链没断
.venv/Scripts/python.exe scripts/audit_verify.py
```

`audit_verify.py` 失败要按**它报的第一个坏行号**去查，不要从头重算——
第一个坏行之前的部分仍然可信，这正是哈希链存在的意义（台账 T13 的验收口径）。

## 复现命令（一条条可直接粘）

```bash
# 降级到本地待补（不写库）
.venv/Scripts/python.exe tools/demo_audit_spool.py

# 降级到队列（需要 Redis）
.venv/Scripts/python.exe tools/demo_audit_queue.py

# 全量演示里也有一次真实降级路径（场景 8 之前）
bash scripts/demo.sh

# 单测口径
.venv/Scripts/python.exe -m pytest tests/test_gateway.py -k fail_closed -q
```

## 验收清单（演练完逐项打勾）

- [ ] 503 的错误体是 `audit_unavailable`，且四个字段齐全
- [ ] 上游日志里**没有**这次请求的推理记录（请求没走到模型）
- [ ] 降级成功的那次，响应头 `X-Gateway-Audit-Id: 0`，且响应码仍 200
- [ ] 补录后 `audit_verify.py` 通过，且补录行的时间戳是**原始**时间，不是补录时间
- [ ] 同一条 `request_id` 只入链一次（D104/D105）

## 常见问题

**Q：为什么不能「异步记账，先答用户」？**
答：那样故障期间的服务就没有留痕。故障恢复后你既不知道缺了哪些请求，也无法向审计方解释
「这段空白是技术问题还是刻意删的」。fail-closed 把「未知」换成「明确的拒绝」——后者可以沟通。

**Q：503 不会把可用性指标打穿吗？**
答：会。这是刻意的取舍：审计不可用时的正确状态是「服务不健康」，而不是「健康但静默丢账」。
如果这个取舍在你的场景里不成立，那是要改台账（追加一行），而不是在代码里偷偷放开。
