"""限流组件单测：窗口、双维度、退补、配置与 fail-open。"""
from __future__ import annotations

import logging

import pytest

from gateway.limit import (
    DEFAULTS,
    ENDPOINTS,
    KIND_REQUESTS,
    KIND_TOKENS,
    Limits,
    SlidingWindowLimiter,
    enforce,
    load_limits,
    refund_amount,
)
from gateway.limit.limiter import DEFAULT_WINDOW_SECONDS


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def clock() -> Clock:
    return Clock()


@pytest.fixture()
def limiter(clock: Clock) -> SlidingWindowLimiter:
    return SlidingWindowLimiter(clock=clock)


class TestAdmit:
    def test_admit_records_call_and_tokens(self, limiter):
        first = limiter.admit("k", req_limit=3, token_limit=100, tokens=40)
        assert first.allowed is True
        assert first.snapshot.req_remaining == 2
        assert first.snapshot.token_remaining == 60

        second = limiter.admit("k", req_limit=3, token_limit=100, tokens=30)
        assert second.snapshot.req_remaining == 1
        assert second.snapshot.token_remaining == 30

    def test_requests_limit_rejects_and_reports_kind(self, limiter):
        for _ in range(2):
            assert limiter.admit("k", req_limit=2, token_limit=0).allowed is True
        denied = limiter.admit("k", req_limit=2, token_limit=0)
        assert denied.allowed is False
        assert denied.kind == KIND_REQUESTS
        assert denied.retry_after >= 1
        assert denied.snapshot.req_remaining == 0

    def test_tokens_limit_rejects_and_reports_kind(self, limiter):
        assert limiter.admit("k", req_limit=0, token_limit=100, tokens=90).allowed
        denied = limiter.admit("k", req_limit=0, token_limit=100, tokens=20)
        assert denied.allowed is False
        assert denied.kind == KIND_TOKENS
        assert denied.snapshot.token_remaining == 10

    def test_rejected_call_is_not_recorded(self, limiter):
        for _ in range(2):
            limiter.admit("k", req_limit=2, token_limit=0)
        before = limiter.peek("k", req_limit=2, token_limit=0)
        limiter.admit("k", req_limit=2, token_limit=0)
        after = limiter.peek("k", req_limit=2, token_limit=0)
        assert before.req_remaining == after.req_remaining == 0

    def test_zero_means_unlimited_not_reject(self, limiter):
        for _ in range(50):
            assert limiter.admit("k", req_limit=0, token_limit=0).allowed is True
        snap = limiter.peek("k", req_limit=0, token_limit=0)
        assert snap.req_limit == 0 and snap.req_remaining == 0

    def test_buckets_are_independent(self, limiter):
        limiter.admit("sub:a:chat", req_limit=1, token_limit=0)
        assert limiter.admit("sub:a:chat", req_limit=1, token_limit=0).allowed is False
        assert limiter.admit("sub:b:chat", req_limit=1, token_limit=0).allowed is True


class TestWindow:
    def test_events_expire_after_window(self, limiter, clock):
        limiter.admit("k", req_limit=1, token_limit=0)
        assert limiter.admit("k", req_limit=1, token_limit=0).allowed is False
        clock.advance(DEFAULT_WINDOW_SECONDS + 0.5)
        assert limiter.admit("k", req_limit=1, token_limit=0).allowed is True

    def test_retry_after_counts_from_earliest_event(self, limiter, clock):
        limiter.admit("k", req_limit=2, token_limit=0)
        clock.advance(40.0)
        limiter.admit("k", req_limit=2, token_limit=0)
        denied = limiter.admit("k", req_limit=2, token_limit=0)
        assert denied.kind == KIND_REQUESTS
        assert denied.retry_after == 20

    def test_token_retry_waits_for_enough_to_expire(self, limiter, clock):
        limiter.admit("k", req_limit=0, token_limit=100, tokens=50)
        clock.advance(10.0)
        limiter.admit("k", req_limit=0, token_limit=100, tokens=50)
        denied = limiter.admit("k", req_limit=0, token_limit=100, tokens=20)
        assert denied.allowed is False
        assert denied.kind == KIND_TOKENS
        assert denied.retry_after == 50

    def test_peek_does_not_record(self, limiter):
        limiter.admit("k", req_limit=5, token_limit=0)
        limiter.peek("k", req_limit=5, token_limit=0)
        snap = limiter.peek("k", req_limit=5, token_limit=0)
        assert snap.req_remaining == 4


class TestRefund:
    def test_partial_refund_frees_tokens(self, limiter):
        limiter.admit("k", req_limit=10, token_limit=1000, tokens=500)
        limiter.refund("k", 400)
        snap = limiter.peek("k", req_limit=10, token_limit=1000)
        assert snap.token_remaining == 900

    def test_full_refund_keeps_call_count(self, limiter):
        limiter.admit("k", req_limit=2, token_limit=1000, tokens=500)
        limiter.refund("k", 500)
        snap = limiter.peek("k", req_limit=2, token_limit=1000)
        assert snap.token_remaining == 1000
        assert snap.req_remaining == 1

    def test_refund_more_than_recorded_never_goes_negative(self, limiter):
        limiter.admit("k", req_limit=2, token_limit=1000, tokens=100)
        limiter.refund("k", 999)
        snap = limiter.peek("k", req_limit=2, token_limit=1000)
        assert snap.token_remaining == 1000

    def test_refund_of_zero_is_noop(self, limiter):
        limiter.admit("k", req_limit=2, token_limit=1000, tokens=100)
        limiter.refund("k", 0)
        limiter.refund("k", -5)
        snap = limiter.peek("k", req_limit=2, token_limit=1000)
        assert snap.token_remaining == 900


class TestConfig:
    def test_defaults_cover_all_endpoints(self):
        limits = load_limits({})
        assert set(limits.table) == set(ENDPOINTS)
        assert limits.of("chat") == DEFAULTS["chat"]

    def test_env_overrides_are_applied(self):
        limits = load_limits({"RATE_LIMIT_CHAT_REQ_PER_MIN": "7", "RATE_LIMIT_CHAT_TOKENS_PER_MIN": "900"})
        assert limits.of("chat") == (7, 900)

    def test_invalid_value_falls_back_with_warning(self, caplog):
        caplog.set_level(logging.WARNING, logger="gateway.limit")
        limits = load_limits({"RATE_LIMIT_AUDIT_REQ_PER_MIN": "abc"})
        assert limits.of("audit")[0] == DEFAULTS["audit"][0]
        assert any("不是整数" in record.message for record in caplog.records)

    def test_negative_value_falls_back_with_warning(self, caplog):
        caplog.set_level(logging.WARNING, logger="gateway.limit")
        limits = load_limits({"RATE_LIMIT_MODELS_REQ_PER_MIN": "-3"})
        assert limits.of("models")[0] == DEFAULTS["models"][0]
        assert any("负数" in record.message for record in caplog.records)

    def test_key_for_prefers_subject_then_host(self):
        limits = load_limits({})
        assert limits.key_for("chat", sub="alice") == "sub:alice:chat"
        assert limits.key_for("auth", host="10.0.0.9") == "ip:10.0.0.9:auth"
        assert limits.key_for("auth") == "ip:unknown:auth"


class TestFailOpen:
    async def test_limiter_error_allows_request(self, caplog):
        class Broken:
            def admit(self, *args, **kwargs):
                raise RuntimeError("bucket exploded")

        caplog.set_level(logging.WARNING, logger="gateway.limit")
        decision = await enforce(Broken(), Limits({"chat": (60, 20000)}), "chat", "k")
        assert decision.allowed is True
        assert decision.snapshot is not None
        assert decision.snapshot.req_limit == 60
        assert any("fail-open" in record.message for record in caplog.records)


class TestRefundAmount:
    def test_full_refund_returns_whole_charge(self):
        assert refund_amount(4128, prompt_tokens=32, used_tokens=12, full=True) == 4128

    def test_normal_settlement_subtracts_usage(self):
        assert refund_amount(4128, prompt_tokens=32, used_tokens=12, full=False) == 4084

    def test_usage_beyond_declared_never_negative(self):
        assert refund_amount(100, prompt_tokens=80, used_tokens=50, full=False) == 0
