# Tasks — gateway-usage-accounting

> 任务按「实现 + 测试 + 质量门」成组；测试随实现同组，不单开验证组。
> 来源：`clarify.md` 的 D64–D73 与 `design.md` 的五条决策。

**状态：2026-12-02 完成。** 证据：全量 `pytest` 353 项 8.5s 通过；`bash scripts/verify.sh` 十段全 OK
（台账 45 条 / 测试 ≥350 / 快照 9 场景 / E13 与用量形状检查）；`bash scripts/demo.sh` 十一个场景通过，
场景 11 实测「上游报 128+40 标 upstream，上游不提用量记 24+53 标 estimate」。
实施期两处更正：`tokens_source` 改为照常参与哈希、补 `tokens_out` 落库（见 clarify 文末）。

## 组 1 — 结算判定与台账字段

- [x] 1.1 新建 `gateway/usage.py`（`settle_usage(usage, *, fallback_in, fallback_out) -> Settled`，混算整条标 `estimate`），`gateway/audit/store.py::append` 增 `tokens_source` 参数，并把此前被丢弃的 `tokens_out` 一并落库（两者照常参与行哈希；`chain.py` 不改，见 clarify「实施期更正」） [spec:gateway-usage-accounting#用量来源进台账且不破坏既有链]
- [x] 1.2 改 `gateway/main.py`：非流式与流式末帧两处采集同时取 `prompt_tokens`，经 `settle_usage` 结算后写入台账与响应；`_prepare_chat` 的 `tokens_in` 注释收窄为预扣专用 [spec:gateway-usage-accounting#用量优先采用上游真值] [spec:gateway-usage-accounting#客户端自报的 token 数只用于预扣]
- [x] 1.3 新建 `tests/test_usage.py`（真值/缺字段/只给一半/全缺 四种输入 × 来源标注），`tests/test_audit.py` 加「旧行无该键 + 新行有该键 → 验链仍 ok」，`tests/test_gateway.py` 与 `tests/test_gateway_stream.py` 各加一条 `tokens_source` 断言 [spec:gateway-usage-accounting#用量来源进台账且不破坏既有链]
- [x] 1.4 质量门：`python -m compileall gateway/` 通过；`pytest tests/test_usage.py tests/test_audit.py -q` 全绿；旧链测试无回归

---

## 组 2 — 建表、演示与文档

- [x] 2.1 `deploy/pg/init/01-audit.sql` 加列 `tokens_out integer NOT NULL DEFAULT 0` 与 `tokens_source text NOT NULL DEFAULT 'estimate'`，附 `ALTER TABLE` 迁移注释 [spec:gateway-usage-accounting#用量来源进台账且不破坏既有链]
- [x] 2.2 `tools/fake_upstream.py` 支持不返回 usage（`FAKE_USAGE=off` 全局；消息含 `NO_USAGE_PROBE` 单次），`tools/demo_flow.py` 新增场景 11「用量来源：真值 vs 估算」，打印两次请求的 `tokens_source` [spec:gateway-usage-accounting#用量优先采用上游真值]
- [x] 2.3 三份文档：`docs/00-decisions.md`（E 节 12→13 条 + E13 行 + 变更记录）、`docs/README.md`（缺口 6 改写）、`docs/02-compliance-lab.md`（§4.5 用量口径段改写） [spec:gateway-chat-contract#用量口径]
- [x] 2.4 `scripts/verify.sh` 新增形状检查：`tokens_out` / `tokens_source` 同时出现在台账写入路径与建表脚本；台账含 E13；文档不再声称用量一律为估算
- [x] 2.5 质量门：全量 `pytest`、`bash scripts/verify.sh`、`bash scripts/demo.sh` 十一场景
