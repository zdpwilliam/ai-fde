"""离线校验 openspec change 的 spec 形状（openspec CLI 不可用时的替代品）。

只覆盖 CLI 会报错/警告的三条，规则与它一致：
  1. 每条 `### Requirement:` 的正文（第一个 `#### Scenario:` 之前的文字）必须含 RFC 2119
     关键词（MUST / SHALL / MUST NOT / SHALL NOT）；
  2. 每条 requirement 至少有一个 `#### Scenario:`；
  3. requirement 正文不超过 500 字符（超了通常说明该拆，或该把例子挪进 scenario）。

CLI 装好后优先跑 `openspec validate <change>`，本脚本只作本地兜底。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

CHANGES = Path("openspec/changes")
SPECS = Path("openspec/specs")
REQ = re.compile(r"^### Requirement: (.+)$")
H2 = re.compile(r"^## ")
SCEN = re.compile(r"^#### Scenario: (.+)$")
RFC2119 = re.compile(r"\b(MUST|SHALL|MUST NOT|SHALL NOT)\b")
MAX_BODY = 500


def check_file(path: Path) -> list[str]:
    problems: list[str] = []
    lines = path.read_text(encoding="utf-8").splitlines()

    req_name = None
    body: list[str] = []
    scenarios = 0
    in_body = False  # 只在第一个 Scenario 之前累积正文

    def flush() -> None:
        if req_name is None:
            return
        text = "\n".join(body).strip()
        if not RFC2119.search(text):
            problems.append(f"{path.name}: 「{req_name}」缺 MUST/SHALL")
        if scenarios == 0:
            problems.append(f"{path.name}: 「{req_name}」没有 Scenario")
        if len(text) > MAX_BODY:
            problems.append(f"{path.name}: 「{req_name}」正文 {len(text)} 字符（> {MAX_BODY}）")

    for line in lines:
        m = REQ.match(line)
        if m:
            flush()
            req_name, body, scenarios, in_body = m.group(1).strip(), [], 0, True
            continue
        if req_name is None:
            continue
        if SCEN.match(line):
            scenarios += 1
            in_body = False
            continue
        if H2.match(line):
            flush()
            req_name, body, scenarios, in_body = None, [], 0, False
            continue
        if in_body:
            body.append(line)
    flush()
    return problems


def main() -> int:
    deltas = sorted(CHANGES.glob("*/specs/*/spec.md"))
    bases = sorted(SPECS.glob("*/spec.md"))
    files = deltas + bases
    if not files:
        print("未找到 spec.md（changes/ 下无 delta，specs/ 下无 base）")
        return 1
    problems = [p for f in files for p in check_file(f)]
    for p in problems:
        print("  FAIL", p)
    if problems:
        print(f"spec 形状校验失败：{len(problems)} 项")
        return 1
    print(f"spec 形状校验通过：{len(files)} 个文件（delta {len(deltas)} / base {len(bases)}）")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    raise SystemExit(main())
