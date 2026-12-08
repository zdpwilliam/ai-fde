"""定压调度器与阶梯扫描（决策 C2）。

- 阶梯：逐档加压，找拐点
- 定压：在拐点 qps 上跑满 duration_s，尾部慢请求等完再判定
- 背压：并发吃满时实际发出量低于目标 qps，如实记录 achieved_qps，不做无意义的补偿

send 是可注入的 awaitable 工厂，因此本模块可完全离线测试（见 tests/test_stage.py）。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable, List, Optional, Sequence

from bench.sla import SLAReport, SLASpec, evaluate

SendFn = Callable[[Any], Awaitable[Any]]


def _as_pool(specs: Any) -> List[Any]:
    """允许传单条 spec 或一个序列 —— 单请求压测不该强迫调用方包成 list。"""
    try:
        pool = list(specs)
    except TypeError:
        pool = [specs]
    if not pool:
        raise ValueError("specs 不能为空")
    return pool


@dataclass(slots=True)
class StageResult:
    qps: float
    duration_s: float
    sent: int
    completed: int
    achieved_qps: float
    max_in_flight: int
    report: SLAReport

    def as_row(self) -> dict:
        return {
            "qps": self.qps,
            "sent": self.sent,
            "completed": self.completed,
            "achieved_qps": round(self.achieved_qps, 2),
            "max_in_flight": self.max_in_flight,
            "ttft_p95_ms": round(self.report.ttft_p95_ms, 1),
            "tpot_p95_ms": round(self.report.tpot_p95_ms, 1),
            "error_rate": round(self.report.error_rate, 4),
            "passed": self.report.passed,
            "violations": "; ".join(self.report.violations),
        }


async def run_stage(
    send: SendFn,
    specs: Iterable[Any],
    sla: SLASpec,
    *,
    qps: float,
    duration_s: float,
    concurrency: int,
) -> StageResult:
    if qps <= 0:
        raise ValueError(f"qps 必须为正，得到 {qps}（qps=0 不表示「不发请求」）")
    if duration_s <= 0:
        raise ValueError(f"duration_s 必须为正，得到 {duration_s}")
    if concurrency <= 0:
        raise ValueError(f"concurrency 必须为正，得到 {concurrency}")

    pool = _as_pool(specs)

    sem = asyncio.Semaphore(concurrency)
    stats = {"inflight": 0, "max": 0}
    loop = asyncio.get_running_loop()

    async def _one(spec: Any) -> Any:
        async with sem:
            stats["inflight"] += 1
            stats["max"] = max(stats["max"], stats["inflight"])
            try:
                return await send(spec)
            finally:
                stats["inflight"] -= 1

    tasks: List[asyncio.Task] = []
    start = loop.time()
    deadline = start + duration_s
    interval = 1.0 / qps
    next_at = start
    idx = 0

    while next_at < deadline:
        now = loop.time()
        if next_at > now:
            await asyncio.sleep(next_at - now)
        tasks.append(asyncio.create_task(_one(pool[idx % len(pool)])))
        idx += 1
        next_at += interval

    raw: Sequence[Any] = await asyncio.gather(*tasks, return_exceptions=True) if tasks else []

    results: List[Any] = []
    for item in raw:
        if isinstance(item, BaseException):
            results.append({"ttft_ms": 0.0, "itl_ms": 0.0, "ok": False, "error": repr(item)})
        else:
            results.append(item)

    sent = len(tasks)
    elapsed = max(loop.time() - start, 1e-9)
    report = evaluate(results, sla)

    return StageResult(
        qps=qps,
        duration_s=duration_s,
        sent=sent,
        completed=len(results),
        achieved_qps=sent / elapsed,
        max_in_flight=stats["max"],
        report=report,
    )


async def sweep(
    send: SendFn,
    specs: Iterable[Any],
    sla: SLASpec,
    *,
    tiers: Sequence[float],
    duration_s: float,
    concurrency: int,
    stop_after_consecutive_failures: Optional[int] = None,
) -> List[StageResult]:
    """逐档加压。连续 N 档违约可提前收手以省机时（单档抖动不算）。"""
    pool = _as_pool(specs)
    out: List[StageResult] = []
    streak = 0
    for q in tiers:
        r = await run_stage(
            send, pool, sla, qps=q, duration_s=duration_s, concurrency=concurrency
        )
        out.append(r)
        if r.report.passed:
            streak = 0
        else:
            streak += 1
            if stop_after_consecutive_failures and streak >= stop_after_consecutive_failures:
                break
    return out
