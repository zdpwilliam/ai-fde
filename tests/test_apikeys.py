"""X-API-Key 通道测试（T11 的第二条凭证通道）。

要钉住的行为有六条，按重要度排：

1. 有效钥匙能直接推理，不需要先换票（这是这个通道存在的全部理由）。
2. 未知钥匙 **401**，不是 500、不是匿名放行。
3. 一条凭证都不带时，消息里必须同时写出两种方式——否则客户端只能猜。
4. 带了 `Authorization` 就只按 Bearer 判，**不向 X-API-Key 回落**：
   错票 + 好钥匙若被接受，等于给「票泄漏」这条路径开了一个后门。
5. 钥匙的 `role` 照样走 RBAC：tenant-user 的钥匙读不了审计。
6. 服务端没配钥匙时说清楚「没配」，而不是「你钥匙错了」。
"""

import pytest
from fastapi.testclient import TestClient

from gateway.auth.apikeys import (
    ApiKeyError,
    ApiKeyPrincipal,
    key_id,
    parse_keys,
    resolve,
)
from gateway.auth.tokens import Claims, issue_token
from gateway.main import Settings, app, build_server

SECRET = "dev-secret-change-me"
KEY_TENANT = "sk-tenant-0001"
KEY_AUDITOR = "sk-audit-0002"
SPEC = f"{KEY_TENANT}:tenant-a:tenant-user,{KEY_AUDITOR}:auditor-a:auditor"


class FakeUpstream:
    def __init__(self, content="好的，这是回答。", tokens=12):
        self.payloads = []
        self._content = content
        self._tokens = tokens

    async def chat(self, payload):
        self.payloads.append(payload)
        return {
            "choices": [{"message": {"content": self._content}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": self._tokens},
        }


@pytest.fixture
def make_client():
    def _make(spec=SPEC, upstream=None, **kw):
        settings = Settings(api_keys_spec=spec, **kw)
        srv = build_server(settings, upstream=upstream or FakeUpstream())
        app.state.srv = srv
        return TestClient(app), srv

    return _make


def body(**kw):
    payload = {"messages": [{"role": "user", "content": "你好"}], "max_tokens": 64}
    payload.update(kw)
    return payload


def rows(srv):
    return srv.audit._backend._rows


class TestParseKeys:
    def test_two_entries(self):
        keys = parse_keys(SPEC)
        assert set(keys) == {KEY_TENANT, KEY_AUDITOR}
        assert keys[KEY_TENANT].sub == "tenant-a"
        assert keys[KEY_TENANT].role == "tenant-user"
        # key_id 是可对外说出的标识：日志里能指认「是哪一把」，但不泄露钥匙。
        assert keys[KEY_TENANT].key_id.startswith("kid-")
        assert KEY_TENANT not in keys[KEY_TENANT].key_id

    def test_empty_spec_is_empty_map(self):
        assert parse_keys("") == {}
        assert parse_keys("   ") == {}

    def test_two_part_entry_rejected(self):
        with pytest.raises(ValueError) as exc:
            parse_keys(f"{KEY_TENANT}:tenant-a")
        message = str(exc.value)
        assert "第 1 段" in message
        assert "三段式" in message
        # 报错会进日志与截图：钥匙本身不能跟着走。
        assert KEY_TENANT not in message

    def test_duplicate_key_rejected(self):
        with pytest.raises(ValueError) as exc:
            parse_keys(f"{KEY_TENANT}:a:tenant-user,{KEY_TENANT}:b:tenant-user")
        assert "重复" in str(exc.value)

    def test_empty_field_rejected(self):
        with pytest.raises(ValueError):
            parse_keys(":tenant-a:tenant-user")

    def test_key_id_is_stable(self):
        assert key_id("sk-x") == key_id("sk-x")
        assert key_id("sk-x") != key_id("sk-y")


class TestResolve:
    def test_known_key(self):
        keys = parse_keys(SPEC)
        principal = resolve(keys, KEY_AUDITOR)
        assert principal.sub == "auditor-a"
        assert principal.role == "auditor"

    def test_unknown_key(self):
        with pytest.raises(ApiKeyError) as exc:
            resolve(parse_keys(SPEC), "sk-not-mine")
        assert "不被接受" in str(exc.value)

    def test_empty_presentation(self):
        with pytest.raises(ApiKeyError):
            resolve(parse_keys(SPEC), "")

    def test_no_keys_configured(self):
        with pytest.raises(ApiKeyError) as exc:
            resolve({}, KEY_TENANT)
        assert "没有配置" in str(exc.value)


class TestClaimsCarrier:
    def test_api_key_claim_never_expires(self):
        claims = Claims(sub="tenant-a", role="tenant-user", exp=0, iat=1, via="api_key")
        # exp=0 是「不按时间过期」，不是「1970 年就过期了」。
        assert claims.expired is False
        assert claims.via == "api_key"

    def test_jwt_claim_expires(self):
        assert Claims(sub="u", role="guest", exp=1, iat=0).expired is True
        assert Claims(sub="u", role="guest", exp=1, iat=0).via == "jwt"


class TestApiKeyOverHttp:
    def test_key_can_infer_without_token(self, make_client):
        client, srv = make_client()
        resp = client.post(
            "/v1/chat/completions", json=body(), headers={"X-API-Key": KEY_TENANT}
        )
        assert resp.status_code == 200
        assert resp.json()["choices"][0]["message"]["content"]
        # 审计要记到钥匙背后的人，不是「匿名请求」。
        assert rows(srv)[0]["actor"] == "tenant-a"
        assert rows(srv)[0]["role"] == "tenant-user"

    def test_unknown_key_is_401(self, make_client):
        client, _ = make_client()
        resp = client.post(
            "/v1/chat/completions", json=body(), headers={"X-API-Key": "sk-forged"}
        )
        assert resp.status_code == 401
        error = resp.json()["error"]
        assert set(error) == {"message", "type", "code", "param"}
        assert "sk-forged" not in resp.text

    def test_no_credentials_names_both_channels(self, make_client):
        client, _ = make_client()
        resp = client.post("/v1/chat/completions", json=body())
        assert resp.status_code == 401
        detail = resp.json()["error"]["message"]
        assert "Bearer" in detail and "X-API-Key" in detail

    def test_unconfigured_server_says_so(self, make_client):
        client, _ = make_client(spec="")
        resp = client.post(
            "/v1/chat/completions", json=body(), headers={"X-API-Key": KEY_TENANT}
        )
        assert resp.status_code == 401
        assert "没有配置" in resp.json()["error"]["message"]

    def test_bad_bearer_does_not_fall_back_to_key(self, make_client):
        client, _ = make_client()
        resp = client.post(
            "/v1/chat/completions",
            json=body(),
            headers={
                "Authorization": "Bearer not-a-real-token",
                "X-API-Key": KEY_TENANT,
            },
        )
        # 回落会让「票坏了就用钥匙」成为一种静默降级，日志里看不出真实通道。
        assert resp.status_code == 401

    def test_key_role_still_goes_through_rbac(self, make_client):
        client, _ = make_client()
        denied = client.get("/v1/audit", headers={"X-API-Key": KEY_TENANT})
        assert denied.status_code == 403
        allowed = client.get("/v1/audit", headers={"X-API-Key": KEY_AUDITOR})
        assert allowed.status_code == 200

    def test_bearer_still_works(self, make_client):
        client, _ = make_client()
        token = issue_token(SECRET, sub="u", role="tenant-user", ttl_s=300)
        resp = client.post(
            "/v1/chat/completions",
            json=body(),
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200

    def test_env_keyring_is_read_at_assembly(self, make_client, monkeypatch):
        monkeypatch.setenv("API_KEYS", "sk-env:env-user:readonly")
        _, srv = make_client(spec="")
        assert len(srv.api_keys) == 1
        principal = next(iter(srv.api_keys.values()))
        assert principal.sub == "env-user"


class TestStartupValidation:
    def test_malformed_spec_fails_assembly(self):
        # 配置错不该在第一次请求时才变成一个 401 谜题：装配期就抛。
        with pytest.raises(ValueError):
            build_server(Settings(api_keys_spec="sk-only-one-field"), upstream=FakeUpstream())
