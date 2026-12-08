# Tasks — gateway-rate-limit

> 状态：已完成（2026-12-02）。证据：`pytest` 318 项全绿（8.6s）、`bash scripts/verify.sh` 九段全过、`bash scripts/demo.sh` 九个场景通过（第 55 次调用命中 429，`Retry-After=58`，六头齐全）。

## 1. 限流组件与账本

- [x] 1.1 新建 `gateway/limit/limiter.py`：额度协议（判定 / 记调用 / 记用量 / 退回 / 快照）与进程内滑动窗口实现，60 秒窗、`0` 语义为不检查 `[spec:gateway-rate-limit#配置与零值语义]`
- [x] 1.2 新建 `gateway/limit/__init__.py`：端点阈值表解析（十键、非法值回落并告警）、计量键拼装（有令牌用主体、登录用来源地址）、判定助手（返回是否放行、命中维度、重试秒数、六项快照）`[spec:gateway-rate-limit#双重额度与判定顺序][spec:gateway-rate-limit#计量主体与来源地址]`
- [x] 1.3 新建 `tests/test_limit.py`：窗口滑动与出窗、`Retry-After` 取最早出窗、两维度独立、`0` 不检查、预扣退补（四种收尾）、缺省阈值回落、账本抛错时 fail-open 决策 `[spec:gateway-rate-limit#用量预扣与四种收尾退补][spec:gateway-rate-limit#窗口与重试口径]`
- [x] 1.4 组内质量门：`pytest tests/test_limit.py` 全绿；`compileall` 通过；回读 `gateway/limit/` 两个文件确认无 HTTP 依赖（可纯单测）

## 2. 端点接线与契约一致性

- [x] 2.1 `gateway/main.py`：五个端点首行接判定（登录按来源地址、其余按主体），判定失败即返回 429 并写一行被限流台账（不写正文）；推理两形态预扣与四种收尾退补 `[spec:gateway-rate-limit#被限流请求的台账留痕][spec:gateway-rate-limit#限流器故障时放行]`
- [x] 2.2 `gateway/contract.py`：扩六个额度头与 `Retry-After`，新增两个短码并把 429 从占位映射改指新码 `[spec:gateway-rate-limit#六个额度响应头][spec:gateway-rate-limit#超额响应形状]`
- [x] 2.3 `tests/test_gateway.py`、`tests/test_gateway_stream.py`：六头存在与递减、429 两码、流式 429 零帧、退补后剩余正确、输入被拦时用量全额退回 `[spec:gateway-chat-contract#错误响应统一形状]`
- [x] 2.4 `tests/test_contract.py`、`tests/test_contract_snapshot.py`、`tests/fixtures/contract_snapshot.json`：头拼装单测、429 指纹场景、快照重新生成并核对 `[spec:gateway-rate-limit#额度信息的字段归属声明]`
- [x] 2.5 `tools/demo_flow.py`：新增第九场景「打穿额度」——连续调用直至 429，打印命中额度、`Retry-After` 与六头
- [x] 2.6 文档与配置：`docs/00-decisions.md` 新增 E11 与变更记录行；`docs/README.md` 补两条已知缺口（单进程前提、代理后地址合并）；`docs/02-compliance-lab.md` 补「限流时客户端看什么、审计员看什么」；`.env.example` 十个键 + `0` 语义注释
- [x] 2.7 `scripts/verify.sh`：十键存在性校验；测试数阈值上调至新基线
- [x] 2.8 组内质量门：全量 `pytest` 全绿；`bash scripts/verify.sh` 全绿；`bash scripts/demo.sh` 九场景通过
