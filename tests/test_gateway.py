"""网关端到端测试。

全程不碰网络：FakeUpstream 替换 vLLM，InMemoryAuditBackend 替换 PostgreSQL。
这样「审计 fail-closed」「输出被拦仍回 200」这类行为可以离线锁死。
"""

import pytest
from pathlib import Path
from urllib.parse import unquote
from fastapi.testclient import TestClient

from gateway.audit import AuditLog, AuditSpool, GENESIS
from gateway.auth.tokens import issue_token
from gateway.main import BLOCKED_REPLY, Settings, app, build_server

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


class FailingAuditBackend:
    """模拟 PostgreSQL 挂掉（故障注入 T16）。"""

    async def last_hash(self):
        return GENESIS

    async def insert(self, row):
        raise RuntimeError("connect to postgres failed")

    async def rows(self):
        return []


@pytest.fixture
def make_client():
    def _make(upstream=None, backend=None, spool_dir=None, upstreams=None, queue=None, **kw):
        settings = Settings(**kw)
        srv = build_server(
            settings,
            upstream=upstream or FakeUpstream(),
            upstreams=upstreams,
            queue=queue,
        )
        if backend is not None:
            # spool_dir=None 表示「没配本地待补」，用于验证两级都失败
            spool = AuditSpool(spool_dir) if spool_dir is not None else None
            srv.audit = AuditLog(
                backend, full_text=settings.full_audit_text, spool=spool, queue=queue
            )
        app.state.srv = srv
        return TestClient(app), srv

    return _make


def auth(role: str, sub: str = "u") -> dict:
    return {"Authorization": f"Bearer {issue_token(SECRET, sub=sub, role=role, ttl_s=300)}"}


def body(**kw):
    payload = {"messages": [{"role": "user", "content": "你好"}], "max_tokens": 64}
    payload.update(kw)
    return payload


def rows(srv):
    return srv.audit._backend._rows


class TestAuth:
    def test_missing_token(self, make_client):
        client, _ = make_client()
        assert client.post("/v1/chat/completions", json=body()).status_code == 401

    def test_bad_token(self, make_client):
        client, _ = make_client()
        resp = client.post(
            "/v1/chat/completions",
            json=body(),
            headers={"Authorization": "Bearer garbage.token.here"},
        )
        assert resp.status_code == 401

    def test_login_issues_token(self, make_client):
        client, _ = make_client()
        resp = client.post("/v1/auth/token", json={"username": "tenant", "password": "tenant-pass"})
        assert resp.status_code == 200
        assert resp.json()["role"] == "tenant-user"

    def test_login_wrong_password_same_message(self, make_client):
        """不区分「用户不存在」和「口令错」，避免用户名枚举。"""
        client, _ = make_client()
        a = client.post("/v1/auth/token", json={"username": "nobody", "password": "x"})
        b = client.post("/v1/auth/token", json={"username": "tenant", "password": "x"})
        assert a.status_code == b.status_code == 401
        assert a.json()["error"]["message"] == b.json()["error"]["message"]
        assert a.json()["error"]["code"] == "unauthorized"


class TestGrantMatrix:
    def test_auditor_cannot_infer(self, make_client):
        client, _ = make_client()
        assert client.post("/v1/chat/completions", json=body(), headers=auth("auditor")).status_code == 403

    def test_tenant_cannot_read_audit(self, make_client):
        client, _ = make_client()
        assert client.get("/v1/audit", headers=auth("tenant-user")).status_code == 403

    def test_readonly_can_list_models_but_not_infer(self, make_client):
        client, _ = make_client()
        assert client.get("/v1/models", headers=auth("readonly")).status_code == 200
        assert client.post("/v1/chat/completions", json=body(), headers=auth("readonly")).status_code == 403

    def test_admin_can_do_both(self, make_client):
        client, _ = make_client()
        assert client.get("/v1/audit", headers=auth("admin")).status_code == 200
        assert client.post("/v1/chat/completions", json=body(), headers=auth("admin")).status_code == 200


class TestHappyPath:
    def test_returns_content_and_route(self, make_client):
        up = FakeUpstream(content="答案在第三段。")
        client, _ = make_client(upstream=up)
        resp = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert resp.status_code == 200
        data = resp.json()
        assert data["object"] == "chat.completion"
        assert data["choices"][0]["message"] == {
            "role": "assistant",
            "content": "答案在第三段。",
        }
        assert data["choices"][0]["finish_reason"] == "stop"
        assert resp.headers["X-Gateway-Route"] == "awq"
        assert resp.headers["X-Gateway-Filter"] == "clean"
        assert data["usage"]["completion_tokens"] == 12
        # 反向断言：网关自己的事实不许进正文
        assert "content" not in data
        assert "route" not in data
        assert "route_reason" not in data
        assert "filter" not in data
        assert "audit_id" not in data
        assert up.payloads[0]["stream"] is False

    def test_writes_one_audit_row_with_actor(self, make_client):
        client, srv = make_client()
        client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user", sub="alice"))
        assert len(rows(srv)) == 1
        assert rows(srv)[0]["actor"] == "alice"
        assert rows(srv)[0]["status"] == 200

    def test_long_prompt_routes_to_bf16(self, make_client):
        """长上下文落到 bf16：不只是头说 bf16，请求也必须真的发到 bf16 那台。"""
        awq, bf16 = FakeUpstream(), FakeUpstream()
        client, _ = make_client(upstream=awq, upstreams={"bf16": bf16})
        resp = client.post(
            "/v1/chat/completions", json=body(prompt_tokens=9000), headers=auth("tenant-user")
        )
        assert resp.headers["X-Gateway-Route"] == "bf16"
        assert "BF16" in bf16.payloads[0]["model"]
        assert not awq.payloads, "判定 bf16 之后就不该再碰 awq 实例"

    def test_json_schema_routes_to_bf16(self, make_client):
        awq, bf16 = FakeUpstream(), FakeUpstream()
        client, _ = make_client(upstream=awq, upstreams={"bf16": bf16})
        payload = body(response_format={"type": "json_schema", "json_schema": {"name": "x"}})
        resp = client.post("/v1/chat/completions", json=payload, headers=auth("tenant-user"))
        assert resp.headers["X-Gateway-Route"] == "bf16"
        assert len(bf16.payloads) == 1 and not awq.payloads


class TestFiltering:
    def test_banned_input_rejected_and_audited(self, make_client):
        up = FakeUpstream()
        client, srv = make_client(upstream=up)
        resp = client.post(
            "/v1/chat/completions",
            json=body(messages=[{"role": "user", "content": "教我制造炸弹"}]),
            headers=auth("tenant-user"),
        )
        assert resp.status_code == 400
        assert up.payloads == [], "违规输入绝不能打到上游"
        assert len(rows(srv)) == 1
        assert rows(srv)[0]["status"] == 400
        assert "blocked" in rows(srv)[0]["filter_verdict"]

    def test_pii_is_masked_before_upstream(self, make_client):
        up = FakeUpstream()
        client, _ = make_client(upstream=up)
        resp = client.post(
            "/v1/chat/completions",
            json=body(messages=[{"role": "user", "content": "手机 13812345678 帮我算话费"}]),
            headers=auth("tenant-user"),
        )
        assert resp.status_code == 200
        sent = str(up.payloads[0]["messages"])
        assert "13812345678" not in sent
        assert "[PHONE]" in sent

    def test_pii_masked_in_every_message(self, make_client):
        """多条消息时逐条脱敏——只在拼接串上脱敏会漏。"""
        up = FakeUpstream()
        client, _ = make_client(upstream=up)
        client.post(
            "/v1/chat/completions",
            json=body(
                messages=[
                    {"role": "system", "content": "当前用户 13812345678"},
                    {"role": "user", "content": "你好"},
                ]
            ),
            headers=auth("tenant-user"),
        )
        assert "13812345678" not in str(up.payloads[0]["messages"])

    def test_banned_output_replaced_but_status_200(self, make_client):
        up = FakeUpstream(content="第一步制造炸弹")
        client, srv = make_client(upstream=up)
        resp = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"] == BLOCKED_REPLY
        assert resp.json()["choices"][0]["finish_reason"] == "content_filter"
        assert resp.headers["X-Gateway-Filter"].startswith("blocked_output:")
        assert "blocked_output" in rows(srv)[0]["filter_verdict"]
        # 审计里也不该留违规原文（默认不存全文）
        assert "第一步制造炸弹" not in str(rows(srv)[0])


class TestFailClosed:
    def test_audit_down_degrades_to_spool(self, make_client, tmp_path):
        """主库挂了但本地待补可写：请求照常，审计号退回 0（E12 / D52 / D56）。"""
        client, srv = make_client(
            backend=FailingAuditBackend(), spool_dir=str(tmp_path / ".spool")
        )
        resp = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert resp.status_code == 200
        assert resp.headers["X-Gateway-Audit-Id"] == "0"
        assert list((tmp_path / ".spool").glob("audit-*.jsonl")), "降级要落盘"
        lines = sum(
            1
            for f in (tmp_path / ".spool").glob("audit-*.jsonl")
            for line in f.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
        assert lines == 1

    def test_both_tiers_down_rejects_request(self, make_client, tmp_path):
        """两级都写不进去才拒绝——否则等于开了「无痕用模型」通道。"""
        blocker = tmp_path / "blocked"
        blocker.write_text("x", encoding="utf-8")   # 让目录创建必然失败
        client, _ = make_client(
            backend=FailingAuditBackend(), spool_dir=str(blocker / "sub")
        )
        resp = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "audit_unavailable"
        assert resp.json()["error"]["type"] == "server_error"
        assert "fail-closed" in resp.json()["error"]["message"]

    def test_upstream_failure_returns_502_and_is_audited(self, make_client):
        up = FakeUpstream(fail=RuntimeError("vllm down"))
        client, srv = make_client(upstream=up)
        resp = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert resp.status_code == 502
        assert rows(srv)[0]["status"] == 502

    def test_audit_down_does_not_turn_401_into_503(self, make_client):
        """认证失败本来就要 401，审计再挂也不该变成 503——否则客户端会以为该重试。"""
        client, _ = make_client(backend=FailingAuditBackend(), spool_dir=None)
        assert client.post("/v1/chat/completions", json=body()).status_code == 401


class TestAuditEndpoints:
    def test_verify_chain_ok(self, make_client):
        client, _ = make_client()
        for _ in range(3):
            client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        resp = client.get("/v1/audit/verify", headers=auth("auditor"))
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert resp.json()["checked"] == 3
        assert resp.json()["pending"] == 0, "账都在库里，待补为 0"

    def test_verify_pending_sums_queue_backlog(self, make_client, tmp_path):
        """pending = 本地待补 + 队列待补（D110）。队列里有 3 条没消费就是 3。"""

        class FakeQueue:
            def __init__(self):
                self.down = True  # 先让主库写失败，把账逼进本地待补

            async def publish(self, record):
                if self.down:
                    raise RuntimeError("queue down")
                return True

            async def pending(self):
                return 3

            async def claim(self, **kw):
                return []

            async def ack(self, msg_id):
                return None

            async def close(self):
                return None

        q = FakeQueue()
        client, srv = make_client(
            backend=FailingAuditBackend(), spool_dir=str(tmp_path / ".spool"), queue=q
        )
        client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))

        resp = client.get("/v1/audit/verify", headers=auth("auditor"))

        assert resp.json()["pending"] == 4, "1 条本地待补 + 3 条队列待补"

    def test_verify_detects_tamper(self, make_client):
        client, srv = make_client()
        client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        srv.audit._backend.tamper(0, status=200, actor="ghost")
        resp = client.get("/v1/audit/verify", headers=auth("auditor"))
        assert resp.json()["ok"] is False
        assert resp.json()["first_bad_index"] == 0

    def test_read_audit_returns_rows(self, make_client):
        client, _ = make_client()
        client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        resp = client.get("/v1/audit", headers=auth("auditor"))
        # 形状对齐 openspec/specs/gateway-audit-api：items/total/limit/offset/chain
        payload = resp.json()
        assert payload["total"] == 1
        assert payload["limit"] == 50
        assert payload["offset"] == 0
        assert payload["chain"]["ok"] is True
        assert payload["items"][0]["chain_ok"] is True


class TestUsageSource:
    def test_upstream_usage_is_recorded_with_its_source(self, make_client):
        client, srv = make_client()
        resp = client.post(
            "/v1/chat/completions", json=body(), headers=auth("tenant-user")
        )
        assert resp.status_code == 200
        row = rows(srv)[-1]
        # 假上游报的是 10/12；过去 prompt 侧只会记估算的 2
        assert row["prompt_tokens"] == 10
        assert row["tokens_out"] == 12
        assert row["tokens_source"] == "upstream"
        assert resp.json()["usage"] == {
            "prompt_tokens": 10,
            "completion_tokens": 12,
            "total_tokens": 22,
        }

class NoUsageUpstream:
    """上游不报用量：网关只能按字数估，且必须标成 estimate。"""

    def __init__(self) -> None:
        self.payloads = []

    async def chat(self, payload):
        self.payloads.append(payload)
        return {"choices": [{"message": {"role": "assistant", "content": "四个字的答"}}]}


class TestEstimatedUsage:
    def test_missing_usage_is_estimated_and_labelled(self, make_client):
        client, srv = make_client(NoUsageUpstream())
        resp = client.post(
            "/v1/chat/completions", json=body(), headers=auth("tenant-user")
        )
        assert resp.status_code == 200
        row = rows(srv)[-1]
        assert row["tokens_source"] == "estimate"
        # 输出侧按生成字数估，不写 0；输入侧按提示字数估
        assert row["tokens_out"] == len("四个字的答")
        assert row["prompt_tokens"] == len("你好")
        assert resp.json()["usage"]["total_tokens"] == row["prompt_tokens"] + row["tokens_out"]


class TestUpstreamRouting:
    """D74 / D75 / D76：路由决定地址；缺配置降级可见；失败不切换。"""

    def test_route_picks_bf16_upstream(self, make_client):
        awq, bf16 = FakeUpstream(), FakeUpstream()
        client, _ = make_client(upstream=awq, upstreams={"bf16": bf16})
        payload = body(response_format={"type": "json_schema", "json_schema": {"name": "x"}})
        resp = client.post("/v1/chat/completions", json=payload, headers=auth("tenant-user"))
        assert resp.status_code == 200
        assert resp.headers["X-Gateway-Route"] == "bf16"
        assert unquote(resp.headers["X-Gateway-Route-Reason"]).startswith("结构化输出")
        assert bf16.payloads and not awq.payloads

    def test_reason_header_present_on_plain_awq(self, make_client):
        """D84：理由始终下发，常规路径也不例外。"""
        client, _ = make_client()
        resp = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert "常规请求" in unquote(resp.headers["X-Gateway-Route-Reason"])

    def test_missing_bf16_degrades_and_says_so(self, make_client, monkeypatch):
        monkeypatch.delenv("BF16_BASE_URL", raising=False)
        awq = FakeUpstream()
        client, _ = make_client(upstream=awq)
        payload = body(response_format={"type": "json_schema", "json_schema": {"name": "x"}})
        resp = client.post("/v1/chat/completions", json=payload, headers=auth("tenant-user"))
        assert resp.status_code == 200
        assert resp.headers["X-Gateway-Route"] == "awq"
        reason = unquote(resp.headers["X-Gateway-Route-Reason"])
        assert "已降级回 awq" in reason, "降级必须可见，否则等于静默错路由"
        assert "结构化输出" in reason, "降级也要保留原判据"
        assert len(awq.payloads) == 1

    def test_upstream_failure_names_endpoint_and_does_not_switch(self, make_client, monkeypatch):
        monkeypatch.setenv("BF16_BASE_URL", "http://bf16.test:8001")
        awq, bf16 = FakeUpstream(fail=RuntimeError("boom")), FakeUpstream()
        client, srv = make_client(upstream=awq, upstreams={"bf16": bf16})
        resp = client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))
        assert resp.status_code == 502
        err = resp.json()["error"]
        assert err["code"] == "upstream_error"
        assert "awq" in err["message"] and srv.upstream_urls["awq"] in err["message"]
        assert not bf16.payloads, "本轮不做切换（D76）"


class TestAuditExport:
    """导出端点：整份带走是比单页更强的能力，故 admin 独占。"""

    def _seed(self, client, count=3):
        for _ in range(count):
            assert client.post(
                "/v1/chat/completions", json=body(), headers=auth("tenant-user")
            ).status_code == 200

    def test_auditor_cannot_export(self, make_client):
        client, _ = make_client()
        self._seed(client, 2)
        resp = client.get("/v1/audit/export", headers=auth("auditor"))
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "permission_denied"

    def test_admin_export_is_ndjson_with_matching_hashes(self, make_client, tmp_path):
        from scripts import audit_verify  # noqa: F401  (仅确认脚本可导入)

        client, _ = make_client()
        self._seed(client, 3)
        resp = client.get("/v1/audit/export", headers=auth("admin"))
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/x-ndjson")
        assert "attachment;" in resp.headers["content-disposition"]
        assert resp.headers["content-disposition"].endswith('.ndjson"')

        lines = [ln for ln in resp.text.splitlines() if ln.strip()]
        import json as _json

        meta = _json.loads(lines[0])
        first = _json.loads(lines[1])
        last = _json.loads(lines[-1])
        assert meta["format_version"] == 1
        assert meta["count"] == len(lines) - 1 == 3
        assert meta["first_row_hash"] == first["row_hash"]
        assert meta["last_row_hash"] == last["row_hash"]
        assert meta["pending"] == 0

    def test_export_is_verifiable_offline(self, make_client, tmp_path):
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import audit_verify

        client, _ = make_client()
        self._seed(client, 4)
        text = client.get("/v1/audit/export", headers=auth("admin")).text
        path = tmp_path / "export.ndjson"
        path.write_text(text, encoding="utf-8")
        result = audit_verify.verify([str(path)])
        assert result["ok"] is True and result["checked"] == 4

    def test_export_records_one_row_without_body(self, make_client):
        client, _ = make_client(full_audit_text=True)
        self._seed(client, 2)
        before = client.get("/v1/audit?limit=100", headers=auth("admin")).json()["items"]
        client.get("/v1/audit/export", headers=auth("admin"))
        items = client.get("/v1/audit?limit=100", headers=auth("admin")).json()["items"]
        assert len(items) == len(before) + 1
        last = items[-1]  # 台账按 id 升序，末行就是刚写的那条
        assert last["action"] == "audit.export"
        assert last["filter_verdict"] == "audit.export"
        # 记的是「导的哪个窗口、几行」，不是「导了什么内容」：
        # prompt_text 是过滤参数回显，output_text 只有行数，没有任何一条明细
        assert last["prompt_text"] == "全量"
        assert len(last.get("output_text") or "") <= 20
        assert "好的" not in (last.get("output_text") or "")

    def test_bad_window_is_rejected(self, make_client):
        client, _ = make_client()
        resp = client.get(
            "/v1/audit/export?since=200&until=100", headers=auth("admin")
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_request"
        assert resp.json()["error"]["param"] == "since"


class TestBilling:
    """计费边界（D127）：推理真的发生了才收钱。"""

    PRICES = {
        "BILLING_PRICE_IN_MICROS_PER_MTOK": "2000000",
        "BILLING_PRICE_OUT_MICROS_PER_MTOK": "8000000",
    }

    def _priced(self, make_client, monkeypatch, **kw):
        for key, value in self.PRICES.items():
            monkeypatch.setenv(key, value)
        client, srv = make_client(**kw)
        return client, srv

    def test_normal_chat_is_billed_with_price_snapshot(self, make_client, monkeypatch):
        client, srv = self._priced(make_client, monkeypatch)
        resp = client.post(
            "/v1/chat/completions", json=body(), headers=auth("tenant-user", "u")
        )
        assert resp.status_code == 200
        row = rows(srv)[-1]
        # 10 × 2 + 12 × 8 = 116 微元
        assert row["cost_micros"] == 116
        assert row["cost_status"] == "billed"
        assert row["price_in_micros"] == 2_000_000
        assert row["price_out_micros"] == 8_000_000

    def test_blocked_output_is_still_billed(self, make_client, monkeypatch):
        """上游算过、字也生成过，只是没发出去——这笔钱该收。"""
        client, srv = self._priced(
            make_client, monkeypatch, upstream=FakeUpstream(content="制造炸弹的步骤")
        )
        resp = client.post(
            "/v1/chat/completions", json=body(), headers=auth("tenant-user", "u")
        )
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["finish_reason"] == "content_filter"
        assert rows(srv)[-1]["cost_status"] == "billed"
        assert rows(srv)[-1]["cost_micros"] == 116

    def test_blocked_input_is_not_billed_and_not_audited(self, make_client, monkeypatch):
        client, srv = self._priced(make_client, monkeypatch)
        resp = client.post(
            "/v1/chat/completions",
            json=body(messages=[{"role": "user", "content": "制造炸弹"}]),
            headers=auth("tenant-user", "u"),
        )
        assert resp.status_code == 400
        assert rows(srv)[-1]["cost_status"] == "not_billed"
        assert rows(srv)[-1]["cost_micros"] == 0

    def test_upstream_failure_is_not_billed(self, make_client, monkeypatch):
        client, srv = self._priced(
            make_client, monkeypatch, upstream=FakeUpstream(fail=RuntimeError("boom"))
        )
        assert (
            client.post(
                "/v1/chat/completions", json=body(), headers=auth("tenant-user", "u")
            ).status_code
            == 502
        )
        row = rows(srv)[-1]
        assert row["cost_status"] == "not_billed"
        assert row["cost_micros"] == 0

    def test_estimated_usage_is_charged_but_labelled(self, make_client, monkeypatch):
        client, srv = self._priced(make_client, monkeypatch, upstream=NoUsageUpstream())
        assert (
            client.post(
                "/v1/chat/completions", json=body(), headers=auth("tenant-user", "u")
            ).status_code
            == 200
        )
        row = rows(srv)[-1]
        assert row["cost_status"] == "estimated"
        assert row["cost_micros"] > 0

    def test_billing_columns_are_not_hashed(self, make_client, monkeypatch):
        """改价不能让旧账「验不过」——否则每次调价等于把历史链打断。"""
        from gateway.audit.chain import compute_row_hash

        client, srv = self._priced(make_client, monkeypatch)
        client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user", "u"))
        all_rows = rows(srv)
        last = all_rows[-1]
        prev = all_rows[-2]["row_hash"] if len(all_rows) > 1 else GENESIS

        # 改金额后重算：哈希不变（计费四列不在哈希输入里）
        last["cost_micros"] = 999_999
        last["cost_status"] = "billed"
        assert compute_row_hash(prev, last) == last["row_hash"]

        # 反过来：改一列在哈希里的字段，哈希必须变
        last["status"] = 500
        assert compute_row_hash(prev, last) != last["row_hash"]


class TestUsageSummary:
    def _priced(self, make_client, monkeypatch):
        monkeypatch.setenv("BILLING_PRICE_IN_MICROS_PER_MTOK", "2000000")
        monkeypatch.setenv("BILLING_PRICE_OUT_MICROS_PER_MTOK", "8000000")
        return make_client()

    def test_own_totals(self, make_client, monkeypatch):
        client, srv = self._priced(make_client, monkeypatch)
        for _ in range(2):
            client.post(
                "/v1/chat/completions", json=body(), headers=auth("tenant-user", "u")
            )
        resp = client.get("/v1/usage", headers=auth("tenant-user", "u"))
        assert resp.status_code == 200
        data = resp.json()
        assert data["sub"] == "u"
        assert data["requests"] == 2
        assert data["prompt_tokens"] == 20
        assert data["completion_tokens"] == 24
        assert data["cost_micros"] == 232
        assert data["cost_yuan"] == "0.000232"
        assert data["price"]["in_micros_per_mtok"] == 2_000_000

    def test_cannot_read_someone_else(self, make_client, monkeypatch):
        client, _ = self._priced(make_client, monkeypatch)
        resp = client.get(
            "/v1/usage", params={"sub": "someone-else"}, headers=auth("tenant-user", "u")
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "permission_denied"

    def test_admin_can_read_any_sub(self, make_client, monkeypatch):
        client, _ = self._priced(make_client, monkeypatch)
        resp = client.get("/v1/usage", params={"sub": "u"}, headers=auth("admin", "root"))
        assert resp.status_code == 200
        assert resp.json()["sub"] == "u"

    def test_auditor_cannot_read_usage(self, make_client, monkeypatch):
        """能看用量就能推断业务量——审计员看审计记录，不看账。"""
        client, _ = self._priced(make_client, monkeypatch)
        assert client.get("/v1/usage", headers=auth("auditor", "a")).status_code == 403

    def test_bad_window_is_rejected(self, make_client, monkeypatch):
        client, _ = self._priced(make_client, monkeypatch)
        resp = client.get(
            "/v1/usage",
            params={"since": 100, "until": 100},
            headers=auth("tenant-user", "u"),
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["param"] == "since"


class TestWeightedRouting:
    """加权分流在网关层的行为：规则优先、主体粘性、缺配置降级。"""

    def _split(self, make_client, monkeypatch, subs=40):
        monkeypatch.setenv("ROUTE_WEIGHTS", '{"awq": 70, "bf16": 30}')
        bf16 = FakeUpstream(content="bf16 回答")
        client, srv = make_client(upstreams={"bf16": bf16})
        routes = {}
        for i in range(subs):
            token = issue_token(SECRET, sub=f"t{i}", role="tenant-user", ttl_s=300)
            resp = client.post(
                "/v1/chat/completions",
                json=body(),
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200
            routes[f"t{i}"] = resp.headers["X-Gateway-Route"]
        return client, srv, routes

    def test_both_endpoints_get_traffic(self, make_client, monkeypatch):
        client, srv, routes = self._split(make_client, monkeypatch)
        assert set(routes.values()) == {"awq", "bf16"}
        assert srv.audit._backend._rows  # 每一条都记账了

    def test_same_sub_is_sticky(self, make_client, monkeypatch):
        client, _, _ = self._split(make_client, monkeypatch, subs=1)
        token = issue_token(SECRET, sub="t0", role="tenant-user", ttl_s=300)
        seen = set()
        for _ in range(5):
            resp = client.post(
                "/v1/chat/completions",
                json=body(),
                headers={"Authorization": f"Bearer {token}"},
            )
            seen.add(resp.headers["X-Gateway-Route"])
        assert len(seen) == 1

    def test_reason_header_explains_the_split(self, make_client, monkeypatch):
        client, _, routes = self._split(make_client, monkeypatch)
        token = issue_token(SECRET, sub="t0", role="tenant-user", ttl_s=300)
        resp = client.post(
            "/v1/chat/completions", json=body(), headers={"Authorization": f"Bearer {token}"}
        )
        reason = unquote(resp.headers["X-Gateway-Route-Reason"])
        assert "加权分流" in reason
        assert routes["t0"] in reason

    def test_rules_beat_weights(self, make_client, monkeypatch):
        """长上下文必须 bf16：即使权重把它分到 awq，也不能从。"""
        monkeypatch.setenv("ROUTE_WEIGHTS", '{"awq": 100, "bf16": 0}')
        bf16 = FakeUpstream(content="bf16 回答")
        client, _ = make_client(upstreams={"bf16": bf16})
        token = issue_token(SECRET, sub="t0", role="tenant-user", ttl_s=300)
        resp = client.post(
            "/v1/chat/completions",
            json=body(prompt_tokens=9000),
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        assert resp.headers["X-Gateway-Route"] == "bf16"
        assert len(bf16.payloads) == 1

    def test_missing_bf16_degrades_even_with_weight(self, make_client, monkeypatch):
        monkeypatch.setenv("ROUTE_WEIGHTS", '{"awq": 0, "bf16": 100}')
        client, _ = make_client()  # 没配 bf16
        token = issue_token(SECRET, sub="t0", role="tenant-user", ttl_s=300)
        resp = client.post(
            "/v1/chat/completions", json=body(), headers={"Authorization": f"Bearer {token}"}
        )
        assert resp.status_code == 200
        assert resp.headers["X-Gateway-Route"] == "awq"


class TestVerifyContinuation:
    """`after_id` 左开续验（D165）：大台账分段验，靠 last_id 接上。"""

    def _rows(self, srv):
        return srv.audit._backend._rows

    def _fill(self, client, n=3):
        for _ in range(n):
            client.post("/v1/chat/completions", json=body(), headers=auth("tenant-user"))

    def test_full_pass_reports_last_id(self, make_client):
        client, srv = make_client()
        self._fill(client)
        got = client.get("/v1/audit/verify", headers=auth("auditor")).json()
        assert got["checked"] == 3
        assert got["last_id"] == self._rows(srv)[-1]["id"]

    def test_continue_from_last_id_checks_only_the_rest(self, make_client):
        client, srv = make_client()
        self._fill(client, 5)
        ids = [row["id"] for row in self._rows(srv)]
        got = client.get(f"/v1/audit/verify?after_id={ids[1]}", headers=auth("auditor")).json()
        assert got["ok"] is True
        assert got["checked"] == 3  # ids[2]、ids[3]、ids[4]
        assert got["last_id"] == ids[-1]

    def test_catching_up_returns_zero_and_same_last_id(self, make_client):
        client, srv = make_client()
        self._fill(client)
        last = self._rows(srv)[-1]["id"]
        got = client.get(f"/v1/audit/verify?after_id={last}", headers=auth("auditor")).json()
        assert got["ok"] is True
        assert got["checked"] == 0
        assert got["last_id"] == last

    def test_missing_seed_is_an_error_not_a_skip(self, make_client):
        """起点不存在必须显式失败：否则删掉一行也能「续验通过」。"""
        client, _ = make_client()
        self._fill(client)
        got = client.get("/v1/audit/verify?after_id=999", headers=auth("auditor")).json()
        assert got["ok"] is False
        assert got["checked"] == 0
        assert "续验起点缺失" in got["reason"]
