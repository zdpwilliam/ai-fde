"""T6: 二维网格执行器（决策 C4）。

设计取舍：
    改 max_num_seqs / max_num_batched_tokens 必须重启 vLLM（不是运行时可调参数），
    所以「重启」这个动作通过 reconfigure 回调注入 —— 测试里换成假函数，
    真实使用时换成 docker compose 重启 + 等 /health。

崩溃安全：每格跑完立刻 append 到 JSONL。resume 时读该文件跳过已完成格子。

两层执行器：
    run_grid        —— 每格一档（给定 qps），只问「这一格达不达标」；
    run_grid_sweep  —— 每格内部再跑阶梯找拐点，每格一份 jsonl。
    真实机时预算（C4 的 12 格 × 阶梯）走后者；前者留给「已知拐点、只复核」的场景。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Union

from bench.sla import SLASpec, find_knee
from bench.stage import StageResult, run_stage, sweep

PathLike = Union[str, Path]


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

    # grid.yaml 里的短名。配置与报告用同一套词汇，免得「配置写 seqs、代码写 max_num_seqs」
    # 这种两套名字在同一份表格里并列。
    @property
    def seqs(self) -> int:
        return self.max_num_seqs

    @property
    def btok(self) -> int:
        return self.max_num_batched_tokens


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


# ── 阶梯网格（T6 的真实形态） ────────────────────────────────────────────────


def grid_cell_path(out_dir: PathLike, exp: str, cell: Cell) -> Path:
    """每格一份文件：文件名就是坐标，报告里贴一张图要能反查回原始数字。"""
    return Path(out_dir) / (
        f"{exp}__seqs{cell.max_num_seqs}__btok{cell.max_num_batched_tokens}.jsonl"
    )


def read_cell_rows(path: PathLike) -> List[Dict[str, Any]]:
    """读一格的 jsonl。坏行、半行、探针行都是数据，不抛异常 —— 崩在写一半不该让整格作废。"""
    rows: List[Dict[str, Any]] = []
    p = Path(path)
    if not p.exists():
        return rows
    with open(p, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def _append_row(path: Path, row: Dict[str, Any]) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _cell_finished(path: Path) -> bool:
    """只有 final 行才算这一格跑完。半截格子必须整个重跑，否则两轮档位会混进同一份文件。"""
    return any(row.get("final") is True for row in read_cell_rows(path))


def _base_row(cell: Cell, exp: str, sla: str, profile: str) -> Dict[str, Any]:
    return {
        "cell": cell.key,
        "seqs": cell.max_num_seqs,
        "btok": cell.max_num_batched_tokens,
        "exp": exp,
        "sla": sla,
        "profile": profile,
    }


def _probe_row(
    probe: Callable[[Cell], Dict[str, Any]], exp: str, sla: str, profile: str, cell: Cell
) -> Dict[str, Any]:
    """每格开工前记录宿主机与显存水位 —— 残留显存会让后一格数字偏低而没人发现。"""
    row = _base_row(cell, exp, sla, profile)
    row["kind"] = "probe"
    try:
        data = probe(cell) or {}
    except Exception as exc:  # noqa: BLE001 - 探针失败不该拦住压测
        row["error"] = f"{type(exc).__name__}: {exc}"
        return row
    if not isinstance(data, dict):
        row["error"] = f"probe 返回值不是 dict: {type(data).__name__}"
        return row
    row.update(data)
    row["kind"] = "probe"  # 探针自带 kind 时也以行类型为准
    return row


def _tier_row(stage: StageResult, cell: Cell, exp: str, sla: str, profile: str) -> Dict[str, Any]:
    row = _base_row(cell, exp, sla, profile)
    row.update(stage.as_row())
    return row


def _best_row(rows: Sequence[StageResult], knee: float) -> Optional[StageResult]:
    if knee <= 0:
        return None
    for r in rows:
        if r.qps == knee and r.report.passed:
            return r
    return None


def _final_row(
    *,
    cell: Cell,
    rows: Sequence[StageResult],
    knee: float,
    exp: str,
    sla: str,
    profile: str,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    """收口行：这一格的拐点与拐点档的实测数字。

    空值一律 None 而不是 0 —— 0 会被出图环节画成「延迟为零」，空值才是「没测到」。
    """
    best = _best_row(rows, knee)
    report = best.report if best is not None else None
    row = _base_row(cell, exp, sla, profile)
    row.update(
        {
            "final": True,
            "qps": knee,
            "passed": knee > 0 and error is None,
            "throughput_req_s": None if best is None else round(best.achieved_qps, 3),
            "throughput_tok_s": None if best is None else round(best.tok_s, 2),
            "ttft_p95": None if report is None else round(report.ttft_p95_ms, 1),
            "tpot_p95": None if report is None else round(report.tpot_p95_ms, 1),
            "error_rate": None if report is None else round(report.error_rate, 4),
            "tiers": len(rows),
            "error": error,
        }
    )
    return row


@dataclass(slots=True)
class CellSummary:
    cell: Cell
    knee_qps: float
    passed: bool
    rows: List[StageResult] = field(default_factory=list)
    best: Optional[StageResult] = None
    error: Optional[str] = None
    reused: bool = False


async def run_grid_sweep(
    cells: Sequence[Cell],
    *,
    reconfigure: ReconfigureFn,
    wait_ready: ReadyFn,
    send: SendFn,
    specs: Sequence[Any],
    sla: SLASpec,
    tiers: Sequence[float],
    duration_s: float,
    concurrency: int,
    out_dir: PathLike,
    exp: str,
    profile: str = "",
    probe: Optional[Callable[[Cell], Dict[str, Any]]] = None,
    resume: bool = True,
    stop_after_consecutive_failures: int = 2,
) -> List[CellSummary]:
    """逐格：改配置 → 等就绪 → 阶梯找拐点 → 收口行。

    每档即时落盘（sweep 的 on_tier），所以崩在第 7 格第 4 档时，
    前 6 格与第 7 格已跑完的 3 档都还在盘上；resume 只跳过有 final 的格子。
    """
    if not cells:
        raise ValueError("cells 不能为空（空网格会安静地跑完 0 格）")
    if not tiers:
        raise ValueError("tiers 不能为空（没有阶梯就找不到拐点）")
    if not exp:
        raise ValueError("exp 不能为空（结果文件按 exp 命名）")

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    summaries: List[CellSummary] = []

    for cell in cells:
        path = grid_cell_path(out, exp, cell)

        if resume and _cell_finished(path):
            final = next(r for r in read_cell_rows(path) if r.get("final") is True)
            summaries.append(
                CellSummary(
                    cell=cell,
                    knee_qps=float(final.get("qps") or 0.0),
                    passed=bool(final.get("passed")),
                    error=final.get("error"),
                    reused=True,
                )
            )
            continue

        path.write_text("", encoding="utf-8")  # 半截格子从头来
        if probe is not None:
            _append_row(path, _probe_row(probe, exp, sla.name, profile, cell))

        rows: List[StageResult] = []

        def _on_tier(stage: StageResult, _path: Path = path, _cell: Cell = cell) -> None:
            rows.append(stage)
            _append_row(_path, _tier_row(stage, _cell, exp, sla.name, profile))

        try:
            await reconfigure(cell)
            await wait_ready(cell)
            await sweep(
                send,
                specs,
                sla,
                tiers=tiers,
                duration_s=duration_s,
                concurrency=concurrency,
                stop_after_consecutive_failures=stop_after_consecutive_failures,
                on_tier=_on_tier,
            )
        except Exception as exc:  # noqa: BLE001 - 单格失败不得中断整轮
            error = f"{type(exc).__name__}: {exc}"
            knee = (
                find_knee([(r.qps, r.report.passed) for r in rows]) if rows else 0.0
            )
            _append_row(
                path,
                _final_row(
                    cell=cell, rows=rows, knee=knee, exp=exp, sla=sla.name,
                    profile=profile, error=error,
                ),
            )
            summaries.append(
                CellSummary(cell=cell, knee_qps=knee, passed=False, rows=rows, error=error)
            )
            continue

        knee = find_knee([(r.qps, r.report.passed) for r in rows])
        _append_row(
            path,
            _final_row(cell=cell, rows=rows, knee=knee, exp=exp, sla=sla.name, profile=profile),
        )
        summaries.append(
            CellSummary(
                cell=cell,
                knee_qps=knee,
                passed=knee > 0,
                rows=rows,
                best=_best_row(rows, knee),
            )
        )

    return summaries
