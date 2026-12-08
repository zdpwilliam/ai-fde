"""T4: 定压调度器与阶梯扫描（决策 C2）。

验证的是调度逻辑本身，所以注入假 send 函数，不需要 GPU 也不需要网络。
plan 点名的 review focus「qps=0 不死锁」在这里锁定：那是 ValueError 而不是 await 永远。
"""
import asyncio
import time

import pytest

from bench.profiles.base import RequestSpec
from bench.sla import SLA_TIERS
from bench.stage import StageResult, run_stage, sweep


def spec(n=4):
    return RequestSpec(prompt_tokens=64, max_tokens=n)


def make_send(delay=0.01, fail_every=0, tracker=None):
    """假 send：固定延迟，可选周期性失败，并记录在飞并发数。"""
    state = {"n": 0, "inflight": 0, "max_inflight": 0}

    async def send(s):
        state["n"] += 1
        state["inflight"] += 1
        state["max_inflight"] = max(state["max_inflight"], state["inflight"])
        try:
            await asyncio.sleep(delay)
            n = state["n"]
            if fail_every and n % fail_every == 0:
                return {"ttft_ms": 0.0, "itl_ms": 0.0, "ok": False}
            return {"ttft_ms": delay * 1000, "itl_ms": delay * 1000, "ok": True}
        finally:
            state["inflight"] -= 1

    send.state = state
    if tracker is not None:
        tracker.append(state)
    return send


class TestRunStage:
    async def test_rejects_non_positive_qps_instead_of_hanging(self):
        with pytest.raises(ValueError, match="qps"):
            await run_stage(make_send(), spec(), SLA_TIERS["standard"], qps=0, duration_s=0.1, concurrency=4)

    async def test_rejects_non_positive_duration(self):
        with pytest.raises(ValueError, match="duration"):
            await run_stage(make_send(), spec(), SLA_TIERS["standard"], qps=5, duration_s=0, concurrency=4)

    async def test_rejects_non_positive_concurrency(self):
        with pytest.raises(ValueError, match="concurrency"):
            await run_stage(make_send(), spec(), SLA_TIERS["standard"], qps=5, duration_s=0.1, concurrency=0)

    async def test_sends_roughly_qps_times_duration(self):
        send = make_send(delay=0.001)
        r = await run_stage(send, spec(), SLA_TIERS["batch"], qps=20, duration_s=0.5, concurrency=8)
        # 20 qps × 0.5s ≈ 10，允许调度抖动 ±2
        assert 8 <= r.sent <= 12
        assert r.completed == r.sent

    async def test_respects_concurrency_limit(self):
        send = make_send(delay=0.05)
        await run_stage(send, spec(), SLA_TIERS["batch"], qps=100, duration_s=0.3, concurrency=3)
        assert send.state["max_inflight"] <= 3

    async def test_backpressure_records_unmet_qps(self):
        """并发吃满时实际发出量应低于目标 qps —— 这是背压，不是 bug，必须如实记录。"""
        send = make_send(delay=0.05)
        r = await run_stage(send, spec(), SLA_TIERS["batch"], qps=100, duration_s=0.3, concurrency=2)
        assert r.achieved_qps < 100

    async def test_aggregates_into_sla_report(self):
        send = make_send(delay=0.001)
        r = await run_stage(send, spec(), SLA_TIERS["batch"], qps=20, duration_s=0.3, concurrency=8)
        assert r.report.n == r.completed
        assert r.report.passed

    async def test_failures_flow_into_error_rate(self):
        send = make_send(delay=0.001, fail_every=2)
        r = await run_stage(send, spec(), SLA_TIERS["batch"], qps=20, duration_s=0.4, concurrency=8)
        assert 0.3 <= r.report.error_rate <= 0.7
        assert not r.report.passed

    async def test_waits_for_tail_requests(self):
        """定压计时只统计发题窗口；已发出的慢请求必须等完，否则会漏掉长尾。"""
        send = make_send(delay=0.2)
        r = await run_stage(send, spec(), SLA_TIERS["batch"], qps=20, duration_s=0.1, concurrency=8)
        assert r.completed == r.sent >= 1

    async def test_cycles_through_specs(self):
        seen = []
        specs = [RequestSpec(prompt_tokens=100 + i, max_tokens=4) for i in range(3)]

        async def send(s):
            seen.append(s.prompt_tokens)
            return {"ttft_ms": 1.0, "itl_ms": 1.0, "ok": True}

        await run_stage(send, specs, SLA_TIERS["batch"], qps=40, duration_s=0.3, concurrency=4)
        assert len(set(seen)) == 3, "应按顺序轮转请求集，而不是重复同一条"

    async def test_result_is_stage_result(self):
        r = await run_stage(make_send(0.001), spec(), SLA_TIERS["standard"], qps=10, duration_s=0.2, concurrency=4)
        assert isinstance(r, StageResult)
        assert r.qps == 10 and r.duration_s == 0.2


class TestSweep:
    async def test_records_each_tier_in_order(self):
        send = make_send(delay=0.001)
        results = await sweep(send, spec(), SLA_TIERS["batch"], tiers=[5, 10, 20], duration_s=0.2, concurrency=8)
        assert [r.qps for r in results] == [5, 10, 20]

    async def test_stops_after_consecutive_failures_when_asked(self):
        """连续两档违约即可提前收手，省机时 —— 但 1 次失败不算（实测会抖动）。"""
        calls = {"n": 0}

        async def send(s):
            calls["n"] += 1
            slow = calls["n"] > 2
            await asyncio.sleep(0.001)
            return {"ttft_ms": 99999.0 if slow else 1.0, "itl_ms": 1.0, "ok": True}

        results = await sweep(
            send, spec(), SLA_TIERS["standard"],
            tiers=[5, 10, 20, 40], duration_s=0.15, concurrency=4,
            stop_after_consecutive_failures=2,
        )
        assert len(results) < 4
        assert any(not r.report.passed for r in results)

    async def test_without_early_stop_runs_all_tiers(self):
        send = make_send(delay=0.001)
        results = await sweep(send, spec(), SLA_TIERS["batch"], tiers=[5, 10], duration_s=0.15, concurrency=4)
        assert len(results) == 2
