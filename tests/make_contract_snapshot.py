"""生成契约字段指纹快照。

唯一入口：`python -m tests.make_contract_snapshot`
只在「响应形状真的变了」时才该跑一次，跑完必须人看 diff——
自动重跑等于把漂移自动合法化，那比没有快照更糟。
"""

import difflib
import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from gateway.main import Settings, app, build_server
from tests.test_contract_snapshot import SCENARIOS, observe

SNAPSHOT_PATH = Path(__file__).parent / "fixtures" / "contract_snapshot.json"


def build_client():
    """与 conftest 等价的装配：真服务 + 假上游 + 内存审计。"""
    settings = Settings(banned=("制造炸弹", "枪支图纸"))
    srv = build_server(settings)
    app.state.srv = srv
    return TestClient(app), srv


def make_client_factory():
    from tests.test_gateway import FakeUpstream
    from tests.test_gateway_stream import StreamingUpstream

    def _make(upstream=None, backend=None, **kw):
        settings = Settings(banned=("制造炸弹", "枪支图纸"), **kw)
        srv = build_server(settings, upstream=upstream or FakeUpstream())
        app.state.srv = srv
        return TestClient(app), srv

    _make.StreamingUpstream = StreamingUpstream
    return _make


def render():
    make_client = make_client_factory()
    return {
        "_how": (
            "由 python -m tests.make_contract_snapshot 生成；"
            "只锁形状，不锁值（id/created/文案都会变）"
        ),
        "scenarios": {name: observe(name, make_client) for name in sorted(SCENARIOS)},
    }


def dump(payload):
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    payload = render()
    text = dump(payload)
    if "--check" in args:
        if not SNAPSHOT_PATH.exists():
            print("MISSING %s（先跑 python -m tests.make_contract_snapshot）"
                  % SNAPSHOT_PATH)
            return 1
        current = SNAPSHOT_PATH.read_text(encoding="utf-8")
        if current == text:
            print("snapshot OK (%d scenarios)" % len(payload["scenarios"]))
            return 0
        print("snapshot DRIFT —— 形状变了。先人看 diff，确认是要改的再重新生成：")
        diff = difflib.unified_diff(
            current.splitlines(), text.splitlines(),
            "snapshot", "now", lineterm="", n=2,
        )
        print("\n".join(list(diff)[:80]))
        return 1
    SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    SNAPSHOT_PATH.write_text(text, encoding="utf-8")
    print("wrote %s (%d scenarios)" % (SNAPSHOT_PATH, len(payload["scenarios"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
