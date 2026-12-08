"""T6: 二维网格执行器（决策 C4）。

设计取舍：
    改 max_num_seqs / max_num_batched_tokens 必须重启 vLLM（不是运行时可调参数），
    所以「重启」这个动作通过 reconfigure 回调注入 —— 测试里换成假函数，
    真实使用时换成 docker compose 重启 + 等 /health。

崩溃安全：每格跑完立刻 append 到 JSONL。resume 时读该文件跳过已完成格子。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set

from bench.sla import SLASpec
from bench.stage import run_stage
from bench.client.models import RequestResult


@dataclass(frozen=True, slots=True)
class Cell:
    """一个网格坐标。"""

    max_num_seqs: int
    max_num_batched_tokens: int

    def __post_init__(self) -> None:
        if self.max_num_seqs <= 0:
            raise ValueError(f"max_num_seqs 必须为正: {self.max_num_seqs}")
        if self.max_num_batched_tokens <= 0:
            raise ValueError(f"max_num_batched_tokens 必须为正: {self.max_num_batched_tokens}")

    @property
    def key(self) -> str:
        return f"seqs={self.max_num_seqs},batched={self.max_num_batched_tokens}"


@dataclass(slots=True)
class CellResult:
    cell: Cell
    achieved_qps: float
    ttft_p95_ms: Optional[float]
    tpot_p95_ms: Optional[float]
    error_rate: float
    passed: bool
    error: Optional[str] = None

    def as_row(self) -> Dict[str, Any]:
        return {
            "cell": self.cell.key,
            "max_num_seqs": self.cell.max_num_seqs,
            "max_num_batched_tokens": self.cell.max_num_batched_tokens,
            "achieved_qps": round(self.achieved_qps, 3),
            "ttft_p95_ms": None if self.ttft_p95_ms is None else round(self.ttft_p95_ms, 2),
            "tpot_p95_ms": None if self.tpot_p95_ms is None else round(self.tpot_p95_ms, 2),
            "error_rate": round(self.error_rate, 5),
            "passed": self.passed,
            "error": self.error,
        }


def plan_grid(seqs: Sequence[int], batched: Sequence[int]) -> List[Cell]:
    """生成网格坐标。外层 seqs、内层 batched，固定顺序便于读日志与 resume。"""
    if not seqs:
        raise ValueError("seqs 不能为空")
    if not batched:
        raise ValueError("batched 不能为空")
    if any(s <= 0 for s in seqs):
        raise ValueError(f"seqs 必须全为正: {list(seqs)}")
    if any(b <= 0 for b in batched):
        raise ValueError(f"batched 必须全为正: {list(batched)}")

    cells: List[Cell] = []
    seen: Set[str] = set()
    for s in seqs:
        for b in batched:
            c = Cell(s, b)
            if c.key not in seen:
                seen.add(c.key)
                cells.append(c)
    return cells


def load_done(path: str) -> Set[str]:
    """读已完成的格子 key。缺失文件、半行、坏行一律跳过 —— resume 不能因此崩。"""
    if not path or not os.path.exists(path):
        return set()
    done: Set[str] = set()
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            key = row.get("cell")
            if isinstance(key, str):
                done.add(key)
    return done


ReconfigureFn = Callable[[Cell], Awaitable[None]]
ReadyFn = Callable[[Cell], Awaitable[None]]
SendFn = Callable[[Any], Awaitable[Any]]


async def run_grid(
    cells: Sequence[Cell],
    *,
    reconfigure: ReconfigureFn,
    wait_ready: ReadyFn,
    send: SendFn,
    specs: Sequence[Any],
    sla: SLASpec,
    qps: float,
    duration_s: float,
    concurrency: int,
    out_path: Optional[str] = None,
    resume: bool = True,
) -> List[CellResult]:
    """逐格执行：改配置 → 等服务就绪 → 单档压测 → 落盘。

    单格失败（重启挂了、全部请求报错）记为 passed=False 并继续下一格；
    把失败原因写进 error 字段，报告里需要如实列出被跳过的格子。
    """
    done = load_done(out_path) if (resume and out_path) else set()
    results: List[CellResult] = []

    for cell in cells:
        if cell.key in done:
            continue

        try:
            await reconfigure(cell)
            await wait_ready(cell)
            stage = await run_stage(
                send, specs, sla,
                qps=qps, duration_s=duration_s, concurrency=concurrency,
            )
            report = stage.report
            res = CellResult(
                cell=cell,
                achieved_qps=stage.achieved_qps,
                ttft_p95_ms=report.ttft_p95_ms,
                tpot_p95_ms=report.tpot_p95_ms,
                error_rate=report.error_rate,
                passed=report.passed,
                error=None if report.passed else "; ".join(report.violations) or None,
            )
        except Exception as exc:  # noqa: BLE001 - 单格失败不得中断整轮
            res = CellResult(
                cell=cell,
                achieved_qps=0.0,
                ttft_p95_ms=None,
                tpot_p95_ms=None,
                error_rate=1.0,
                passed=False,
                error=f"{type(exc).__name__}: {exc}",
            )

        results.append(res)

        if out_path:
            with open(out_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(res.as_row(), ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())

    return results


def best_cell(results: Sequence[CellResult]) -> Optional[CellResult]:
    """在通过的格子里挑 TPOT 最低的（同 TPOT 取 QPS 高者）。

    选 TPOT 而不是 QPS：C1 的 SLA 是「TTFT/TPOT p95 达标」，
    先满足延迟再看吞吐，否则会选出「吞吐高但用户已经在等逐字输出」的配置。
    """
    ok = [r for r in results if r.passed and r.tpot_p95_ms is not None]
    if not ok:
        return None
    return min(ok, key=lambda r: (r.tpot_p95_ms, -r.achieved_qps))
