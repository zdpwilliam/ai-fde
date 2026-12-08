import time

import pytest

from gateway.auth.tokens import Claims, TokenError, decode_token, issue_token

SECRET = "s3cr3t-for-test"


class TestRoundtrip:
    def test_carries_subject_and_role(self):
        tok = issue_token(SECRET, sub="alice", role="auditor", ttl_s=60)
        claims = decode_token(SECRET, tok)
        assert isinstance(claims, Claims)
        assert claims.sub == "alice"
        assert claims.role == "auditor"

    def test_three_segments(self):
        tok = issue_token(SECRET, sub="a", role="tenant-user", ttl_s=60)
        assert len(tok.split(".")) == 3


class TestRejection:
    def test_wrong_secret(self):
        tok = issue_token(SECRET, sub="a", role="tenant-user", ttl_s=60)
        with pytest.raises(TokenError, match="签名"):
            decode_token("another-secret", tok)

    def test_expired(self):
        tok = issue_token(SECRET, sub="a", role="tenant-user", ttl_s=-1)
        with pytest.raises(TokenError, match="过期"):
            decode_token(SECRET, tok)

    def test_tampered_payload_is_rejected(self):
        """把 role 改成 admin 也必须被拒——这正是「不能只解码不看签名」的原因。"""
        import base64
        import json

        tok = issue_token(SECRET, sub="a", role="tenant-user", ttl_s=60)
        head, body, sig = tok.split(".")
        raw = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        raw["role"] = "admin"
        forged_body = (
            base64.urlsafe_b64encode(json.dumps(raw).encode()).decode().rstrip("=")
        )
        with pytest.raises(TokenError, match="签名"):
            decode_token(SECRET, f"{head}.{forged_body}.{sig}")

    def test_malformed(self):
        with pytest.raises(TokenError, match="格式"):
            decode_token(SECRET, "not-a-token")

    def test_empty(self):
        with pytest.raises(TokenError):
            decode_token(SECRET, "")

    def test_garbage_payload_with_valid_length(self):
        with pytest.raises(TokenError):
            decode_token(SECRET, "aaa.bbb.ccc")
