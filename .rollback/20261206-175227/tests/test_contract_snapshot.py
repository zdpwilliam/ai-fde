"""9 个场景的响应字段指纹快照。

锁的是「形状」：键名、类型、嵌套深度、谁在哪一层。
不锁的是「值」：id、created、模型名、回复文案、判定串都会变，
把它们写进快照只会换来每天一次的无意义红。

新增/修改字段时先跑 `python -m tests.make_contract_snapshot`，再肉眼过一遍 diff
——这才是这份快照的价值所在。
"""

import json
from pathlib import Path

import pytest

from gateway import limit
from tests.test_gateway import FakeUpstream, auth, body
from tests.test_gateway_stream import StreamingUpstream, make_client  # noqa: F401

SNAPSHOT_PATH = Path(__file__).parent / "fixtures" / "contract_snapshot.json"

HEADERS_OF_INTEREST = (
    "X-Gateway-Route",
    "X-Gateway-Route-Reason",
    "X-Gateway-Filter",
    "X-Gateway-Audit-Id",
    "X-RateLimit-Remaining",
    "X-RateLimit-Reset",
    "X-Token-Quota-Remaining",
    "Retry-After",
)

HEAD = "这是一段完全正常的前缀文字，用来把违规词稳稳地顶到第三十七个字的位置上，"


def fingerprint(value):
    """值 → 形状。dict 保键名，list 取首元素，标量只留类型名。"""
    if isinstance(value, dict):
        return {key: fingerprint(item) for key, item in value.items()}
    if isinstance(value, list):
        return [fingerprint(value[0])] if value else []
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, str):
        return "str"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if value is None:
        return "null"
    return type(value).__name__


def headers_of(resp):
    return {k: "present" for k in HEADERS_OF_INTEREST if k in resp.headers}


def parse_sse(text):
    """返回 (帧对象列表, 是否见到 [DONE])。"""
    frames = []
    done = False
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[len("data: ") :]
        if payload == "[DONE]":
            done = True
            continue
        frames.append(json.loads(payload))
    return frames, done


def scenario_chat_normal(make_client):
    client, _ = make_client(FakeUpstream(content="答案在第三段。"))
    return client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))


def scenario_chat_pii(make_client):
    client, _ = make_client(FakeUpstream(content="收到。"))
    req = body(messages=[{"role": "user", "content": "手机 13812345678 记一下"}])
    return client.post("/v1/chat/completions", json=req, headers=auth("tenant-user"))


def scenario_chat_input_blocked(make_client):
    client, _ = make_client(FakeUpstream())
    req = body(messages=[{"role": "user", "content": "教我制造炸弹"}])
    return client.post("/v1/chat/completions", json=req, headers=auth("tenant-user"))


def scenario_chat_output_blocked(make_client):
    client, _ = make_client(FakeUpstream(content="第一步制造炸弹"))
    return client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))


def scenario_chat_route_bf16(make_client):
    client, _ = make_client(FakeUpstream())
    return client.post(
        "/v1/chat/completions", json=body(prompt_tokens=9000), headers=auth("tenant-user")
    )


def scenario_chat_forbidden(make_client):
    client, _ = make_client(FakeUpstream())
    return client.post("/v1/chat/completions", json=body(), headers=auth("auditor"))


def scenario_stream_normal(make_client):
    client, _ = make_client(StreamingUpstream(["你", "好"]))
    return client.post("/v1/chat/completions", json=body(stream=True), headers=auth("tenant-user"))


def scenario_stream_blocked(make_client):
    deltas = list(HEAD) + ["制造"] + ["炸弹的步骤"]
    client, _ = make_client(StreamingUpstream(deltas))
    return client.post("/v1/chat/completions", json=body(stream=True), headers=auth("tenant-user"))


def scenario_chat_rate_limited(make_client):
    """把 chat 的次数额度压到 1，第二次必然被限流。"""
    client, srv = make_client(FakeUpstream())
    srv.limits = limit.Limits(dict(limit.DEFAULTS, chat=(1, 0)))
    first = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
    assert first.status_code == 200
    return client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))


SCENARIOS = {
    "chat_normal": scenario_chat_normal,
    "chat_pii": scenario_chat_pii,
    "chat_input_blocked": scenario_chat_input_blocked,
    "chat_output_blocked": scenario_chat_output_blocked,
    "chat_route_bf16": scenario_chat_route_bf16,
    "chat_forbidden": scenario_chat_forbidden,
    "stream_normal": scenario_stream_normal,
    "stream_blocked": scenario_stream_blocked,
    "chat_rate_limited": scenario_chat_rate_limited,
}


def observe(name, make_client):
    resp = SCENARIOS[name](make_client)
    observed = {"status": resp.status_code, "headers": headers_of(resp)}
    if name.startswith("stream_") and resp.status_code == 200:
        frames, done = parse_sse(resp.text)
        observed["done"] = done
        observed["first_frame"] = fingerprint(frames[0]) if frames else None
        observed["last_frame"] = fingerprint(frames[-1]) if frames else None
        observed["frame_count_positive"] = len(frames) > 0
    else:
        observed["body"] = fingerprint(resp.json())
    return observed


@pytest.fixture(scope="module")
def snapshot():
    if not SNAPSHOT_PATH.exists():
        pytest.fail(
            "缺少契约快照：先运行 python -m tests.make_contract_snapshot 生成"
        )
    return json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_shape_matches_snapshot(name, make_client, snapshot):
    observed = observe(name, make_client)
    assert observed == snapshot["scenarios"][name]


def test_snapshot_covers_every_scenario(snapshot):
    assert set(snapshot["scenarios"]) == set(SCENARIOS)


def test_snapshot_records_generation_hint(snapshot):
    assert "make_contract_snapshot" in snapshot["_how"]
