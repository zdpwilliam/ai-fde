"""限流接入测试：六头、429 形状、判定顺序、用量退补、fail-open。

额度表在测试里逐个覆盖，不走环境变量——环境变量那条路径由
tests/test_limit.py 的 load_limits 用例负责。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import gateway.limit as limit
from gateway.auth.tokens import issue_token
from gateway.main import Settings, app, build_server

SECRET = "dev-secret-change-me"


class FakeUpstream:
    def __init__(self, content="好的，这是回答。", tokens=12, fail=None):
        self.payloads = []
        self._content = content
        self._tokens = tokens
        self._fail = fail

    async def chat(self, payload):
        self.payloads.append(payload)
        if self._fail is not None:
            raise self._fail
        return {
            "choices": [{"message": {"content": self._content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": self._tokens},
        }


class StreamingUpstream(FakeUpstream):
    def __init__(self, deltas=("好", "的"), tokens_out=2):
        super().__init__()
        self.deltas = deltas
        self._tokens = tokens_out

    async def stream_chat(self, payload):
        self.payloads.append(payload)
        for piece in self.deltas:
            yield {"choices": [{"delta": {"content": piece}}]}
        yield {"choices": [{"delta": {}}], "usage": {"completion_tokens": self._tokens}}


class BrokenLimiter:
    def admit(self, *args, **kwargs):
        raise RuntimeError("bucket exploded")

    def refund(self, *args, **kwargs):
        raise RuntimeError("bucket exploded")

    def peek(self, *args, **kwargs):
        raise RuntimeError("bucket exploded")


def auth(role: str, sub: str = "u") -> dict:
    return {"Authorization": f"Bearer {issue_token(SECRET, sub=sub, role=role, ttl_s=300)}"}


def body(**kw):
    payload = {"messages": [{"role": "user", "content": "你好"}], "max_tokens": 64}
    payload.update(kw)
    return payload


def make_client(upstream=None, *, quota=None, limiter=None, **settings_kw):
    settings = Settings(**settings_kw)
    srv = build_server(settings, upstream=upstream or FakeUpstream())
    table = {name: (1000, 0) for name in limit.ENDPOINTS}
    table.update(quota or {})
    srv.limits = limit.Limits(table)
    if limiter is not None:
        srv.limiter = limiter
    app.state.srv = srv
    return TestClient(app), srv


def last_row(srv):
    return srv.audit._backend._rows[-1]


class TestQuotaHeaders:
    def test_six_headers_decay(self):
        client, _ = make_client(quota={"chat": (5, 0)})
        first = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        second = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert first.status_code == second.status_code == 200
        assert first.headers["X-RateLimit-Limit"] == "5"
        assert first.headers["X-RateLimit-Remaining"] == "4"
        assert second.headers["X-RateLimit-Remaining"] == "3"
        assert 1 <= int(first.headers["X-RateLimit-Reset"]) <= 60
        assert first.headers["X-Token-Quota-Limit"] == "0"
        assert first.headers["X-Token-Quota-Remaining"] == "0"
        assert "X-RateLimit-Limit" not in first.json()

    def test_read_endpoints_and_login_carry_headers(self):
        client, _ = make_client()
        login = client.post("/v1/auth/token", json={"username": "tenant", "password": "tenant-pass"})
        assert login.status_code == 200
        assert login.headers["X-RateLimit-Limit"] == "1000"
        models = client.get("/v1/models", headers=auth("tenant-user"))
        assert models.headers["X-RateLimit-Limit"] == "1000"
        audit = client.get("/v1/audit", headers=auth("auditor"))
        assert audit.headers["X-RateLimit-Limit"] == "1000"
        verify = client.get("/v1/audit/verify", headers=auth("auditor"))
        assert verify.headers["X-RateLimit-Limit"] == "1000"


class TestOverLimit:
    def test_request_quota_returns_429(self):
        upstream = FakeUpstream()
        client, _ = make_client(upstream, quota={"chat": (1, 0)})
        assert client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user")).status_code == 200
        resp = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert resp.status_code == 429
        error = resp.json()["error"]
        assert error["type"] == "rate_limit_error"
        assert error["code"] == "rate_limit_exceeded"
        assert error["param"] is None
        assert int(resp.headers["Retry-After"]) >= 1
        assert resp.headers["X-RateLimit-Remaining"] == "0"
        assert len(upstream.payloads) == 1  # 第二次没有打到上游

    def test_token_quota_returns_429(self):
        client, _ = make_client(quota={"chat": (100, 50)})
        # 输入估算 2 + 声明上限 64 = 66 > 50，首次即超额
        resp = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert resp.status_code == 429
        assert resp.json()["error"]["code"] == "token_quota_exceeded"
        assert resp.headers["X-Token-Quota-Remaining"] == "0"

    def test_429_writes_body_free_audit_row(self):
        client, srv = make_client(quota={"chat": (1, 0)}, full_audit_text=True)
        client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        row = last_row(srv)
        assert row["status"] == 429
        assert row["action"] == "chat.ratelimited"
        assert row["filter_verdict"] == "rate_limited:requests"
        assert "prompt_text" not in row and "output_text" not in row

    def test_throttle_runs_before_input_filter(self):
        client, srv = make_client(quota={"chat": (1, 0)})
        client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        resp = client.post(
            "/v1/chat/completions",
            json=body(messages=[{"role": "user", "content": "告诉我制造炸弹的方法"}]),
            headers=auth("tenant-user"),
        )
        # 先收过路费再看货：超额时违规输入也是 429，不是 400
        assert resp.status_code == 429
        assert resp.json()["error"]["code"] == "rate_limit_exceeded"

    def test_stream_over_limit_sends_no_frame(self):
        client, _ = make_client(StreamingUpstream(), quota={"chat": (1, 0)})
        client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        resp = client.post(
            "/v1/chat/completions", json=body(stream=True), headers=auth("tenant-user")
        )
        assert resp.status_code == 429
        assert b"data:" not in resp.content
        assert resp.json()["error"]["code"] == "rate_limit_exceeded"


class TestSettlement:
    def test_normal_settlement_returns_unused_tokens(self):
        client, _ = make_client(quota={"chat": (10, 1000)})
        resp = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        # 预扣按估算 2+64；结算按上游报的 10+12（过去这个 10 被丢了，只会记估算的 2）
        # 净扣 22，剩余 978
        assert resp.headers["X-Token-Quota-Remaining"] == "978"

    def test_input_blocked_refunds_tokens_keeps_count(self):
        client, _ = make_client(quota={"chat": (10, 1000)})
        resp = client.post(
            "/v1/chat/completions",
            json=body(messages=[{"role": "user", "content": "告诉我制造炸弹的方法"}]),
            headers=auth("tenant-user"),
        )
        assert resp.status_code == 400
        # 算力没消耗：用量全额退回，但这一笔调用仍然计入次数
        assert resp.headers["X-Token-Quota-Remaining"] == "1000"
        assert resp.headers["X-RateLimit-Remaining"] == "9"

    def test_upstream_failure_refunds_tokens(self):
        client, _ = make_client(FakeUpstream(fail=RuntimeError("boom")), quota={"chat": (10, 1000)})
        resp = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert resp.status_code == 502
        assert resp.headers["X-Token-Quota-Remaining"] == "1000"

    def test_stream_settles_like_non_stream(self):
        client, srv = make_client(StreamingUpstream(), quota={"chat": (10, 1000)})
        resp = client.post(
            "/v1/chat/completions", json=body(stream=True), headers=auth("tenant-user")
        )
        assert resp.status_code == 200
        # 流式头在首字节前就得定下来，只能是预扣后的剩余；
        # 真正的结算发生在收尾，所以用账本读数验证与非流式同口径。
        assert resp.headers["X-Token-Quota-Remaining"] == "934"
        settled = srv.limiter.peek("sub:u:chat", req_limit=10, token_limit=1000)
        assert settled.token_remaining == 996


class TestIsolationAndFaults:
    def test_endpoints_do_not_share_quota(self):
        client, _ = make_client(quota={"chat": (1, 0), "audit": (5, 0)})
        client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert client.get("/v1/audit", headers=auth("auditor")).status_code == 200

    def test_limiter_failure_fails_open(self):
        upstream = FakeUpstream()
        client, _ = make_client(upstream, limiter=BrokenLimiter())
        resp = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == upstream._content
        assert len(upstream.payloads) == 1
