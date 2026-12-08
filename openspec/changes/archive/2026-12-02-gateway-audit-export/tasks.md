# tasks — 审计导出与独立验链

> 状态：**已完成（2026-12-02）**。决策见 `clarify.md`（D86–D100）。
>
> 实施记录：
> - 证据：`pytest` 384 项（9.2s）、`bash scripts/verify.sh` 十段 OK、`bash scripts/demo.sh` 十一场景全过（导出不新增演示场景，见 2.7）。
> - 实施期细化 ①：meta 在首行、条数又必须自洽，故导出开始先取台账**当前最大 id** 作快照上界（`snapshot_id()`），只导出到该边界；否则「边写边导」时 meta 的 count 与末行指纹必然说谎。
> - 实施期细化 ②：台账里的 `ts` 是可读 ISO 文本，而导出时间窗参数是 epoch；`iter_rows` 两种都接受，**认不出的时间不进窗**（不按 0 处理，避免混进「从远古到现在」）。
> - 实施期细化 ③：导出这行台账**不走 fail-closed**——导出已产出并要开始回字节，此刻因审计写不进去把 200 变 5xx，等于惩罚一个正当的合规动作；失败只 warning。

## 组 1 · 导出件与离线验链（契约与工具）

- [x] 1.1 新增 `gateway/audit/export.py`：`build_meta()` / `export_rows()` / `export_to_file()`；meta 与记录的共同出口唯一，不允许按字段白名单输出 `[spec:gateway-audit-api#导出件形状与自证完整]`
- [x] 1.2 `gateway/audit/store.py` 增只读迭代器 `iter_rows(since=None, until=None)`：按 `id` 升序、左闭右开、不触碰 spool `[spec:gateway-audit-api#导出件形状与自证完整]`
- [x] 1.3 新增 `scripts/audit_verify.py`：纯标准库、自带 `compute_row_hash` 等价实现、逐行复算、报首坏行、支持多件接续 `[spec:gateway-audit-api#独立验链结论可离线复算]`
- [x] 1.4 新增 `scripts/audit_export.py`：CLI 导出，复用 1.1 的 `export_to_file()` `[spec:gateway-audit-api#导出件形状与自证完整]`
- [x] 1.5 新增 `tests/test_audit_export.py`：导出→验链通过、篡改一行被定位、待补行不入件、时间范围左闭右开、跨件接续、`compute_row_hash` 等价性、验链脚本文本层的 import 白名单 `[spec:gateway-audit-api#独立验链结论可离线复算]`
- [x] 1.6 质量门：`pytest tests/test_audit_export.py` 全绿；`compileall gateway scripts` 通过

## 组 2 · 端点装配、留痕与文档

- [x] 2.1 `gateway/main.py` 新增 `GET /v1/audit/export`：admin 判定早于读表、流式 NDJSON、`Content-Disposition`、参数校验 400、错误走统一错误层 `[spec:gateway-audit-api#导出件形状与自证完整]`
- [x] 2.2 导出动作记一行台账：`action="audit.export"`、不写正文；记失败只 warning 不影响已开始的流 `[spec:gateway-audit-api#导出件形状与自证完整]`
- [x] 2.3 `tests/test_gateway.py` 补三例：admin-only 403、导出头与末行哈希一致、`since >= until` 400 `[spec:gateway-audit-api#导出件形状与自证完整]`
- [x] 2.4 `docs/02-compliance-lab.md` 新增「导出与独立验链」：对方怎么验、我方怎么留痕、导出件的边界（证明内容未被替换，不证明来源可信）`[spec:gateway-audit-api#独立验链结论可离线复算]`
- [x] 2.5 `docs/00-decisions.md` 新增 E15 与变更记录行；`docs/README.md` 补一条缺口：「导出件含正文，按敏感数据管理」
- [x] 2.6 `scripts/verify.sh` 加：两个脚本存在且可执行、验链脚本 import 白名单、README 缺口条数同步
- [x] 2.7 质量门：全量 `pytest`；`bash scripts/verify.sh`；`bash scripts/demo.sh`（不新增演示场景——导出是运维动作，演示里放不下，改由 verify 与测试守）
