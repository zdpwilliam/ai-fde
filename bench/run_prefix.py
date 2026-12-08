"""T8 前缀缓存三档对照（台账 C6）。

    python -m bench.run_prefix --duration 120
    python -m bench.run_prefix --reuse 0,0.9 --concurrency 1,2,4 --dry-run

单一变量：复用率 0 / 0.5 / 0.9 × 递增并发。prompt 长度分布、output 长度分布、
SLA 档位、并发阶梯全部固定，只有「多少请求带共享前缀」在变 —— 否则曲线里混进了
第二个变量，读出来的降幅就不知道是谁贡献的。

输出：`bench/results/E1-3__reuse{R}.csv`，列固定为
`achieved_qps,ttft_p50_ms,tpot_p95_ms,reuse,concurrency,error_rate,passed`。
`analysis/plots.py` 的「前缀缓存复用率」那张图直接吃这批文件（前 3 列就是它要的）。

验收：复用率 0.9 的聚合 TTFT 中位数比 0 低 ≥20%。不达不报错、不造数，只打印可能原因
（缓存没开 / 前缀不够长 / 并发太小压根没排队）—— 实验做不出来也是一种结果，
但「做不出来却写成了做出来」不是。
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from bench.sla import SLA_TIERS, percentile
from bench.stage import StageResult, ok_ttfts, run_stage

RESULTS = Path(__file__).resolve().parent / "results"

REUSE_LEVELS: Tuple[float, ...] = (0.0, 0.5, 0.9)
# 递增并发：每档只测一个「并发上限」，不设 qps 天花板，让引擎自己排队。
CONCURRENCY_LADDER: Tuple[int, ...] = (1, 2, 4, 8, 16, 32)
DEFAULT_DURATION_S = 120.0
DEFAULT_SEED = 41
DEFAULT_POOL = 64
# 无节流：请求发得比引擎能处理得更快，backlog 才会真的排起来。
UNTHROTTLED_QPS = 10_000.0

TARGET_GAIN = 0.20
CSV_HEADER = (
    "achieved_qps",
    "ttft_p50_ms",
    "tpot_p95_ms",
    "reuse",
    "concurrency",
    "error_rate",
    "passed",
)

SendFn = Callable[[Any], Awaitable[Any]]


def _reuse_tag(reuse: float) -> str:
    """0.9 → "0.9"，0 → "0"：文件名要能被人肉认出来，也别出现 0.900000 这种尾巴。"""
    return f"{float(reuse):g}"


def reuse_csv_path(results_dir: Path | str, reuse: float) -> Path:
    """`E1-3__reuse0.9.csv`。文件名里的 `__reuse` 是 plots.py 的解析锚，改这里要同步改那边。"""
    return Path(results_dir) / f"E1-3__reuse{_reuse_tag(reuse)}.csv"


@dataclass(slots=True)
class ReuseRow:
    """一个 (复用率, 并发) 格子。"""

    reuse: float
    concurrency: int
    stage: StageResult

    def as_row(self) -> Dict[str, Any]:
        return {
            "achieved_qps": round(self.stage.achieved_qps, 2),
            "ttft_p50_ms": round(self.stage.ttft_p50_ms, 1),
            "tpot_p95_ms": round(self.stage.report.tpot_p95_ms, 1),
            "reuse": self.reuse,
            "concurrency": self.concurrency,
            "error_rate": round(self.stage.report.error_rate, 4),
            "passed": self.stage.report.passed,
        }


@dataclass(slots=True)
class ReuseMatrix:
    """整轮结果。原始 TTFT 单独留着：聚合中位数只能在原始样本上算。"""

    rows: List[ReuseRow]
    ttfts: Dict[float, List[float]]

    def rows_for(self, reuse: float) -> List[ReuseRow]:
        return [r for r in self.rows if r.reuse == float(reuse)]


def write_reuse_csv(path: Path | str, rows: Iterable[ReuseRow]) -> Path:
    """按固定列序落盘。缺格子（某档没跑）就是缺行，不补零行。"""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(CSV_HEADER)
        for row in rows:
            data = row.as_row()
            writer.writerow([data[col] for col in CSV_HEADER])
    return out


def _recording_send(send: SendFn, sink: List[Any]) -> SendFn:
    """包一层记录原始结果：聚合 P50 要用真样本，不能把每格的 P50 再平均一次。"""

    async def _wrapped(spec: Any) -> Any:
        result = await send(spec)
        sink.append(result)
        return result

    return _wrapped


async def run_reuse_matrix(
    send: SendFn,
    *,
    sla: Any,
    profile_factory: Callable[[float], Any],
    reuse_levels: Sequence[float] = REUSE_LEVELS,
    ladder: Sequence[int] = CONCURRENCY_LADDER,
    duration_s: float = DEFAULT_DURATION_S,
    seed: int = DEFAULT_SEED,
    pool_size: int = DEFAULT_POOL,
    qps: float = UNTHROTTLED_QPS,
) -> ReuseMatrix:
    """逐格跑。顺序是「外层复用率、内层并发」，同一档执行的引擎状态最接近。"""
    if not reuse_levels:
        raise ValueError("reuse_levels 不能为空")
    if not ladder:
        raise ValueError("concurrency 阶梯不能为空")

    rows: List[ReuseRow] = []
    ttfts: Dict[float, List[float]] = {}
    for reuse in reuse_levels:
        level = float(reuse)
        specs = profile_factory(level).sample(pool_size, seed=seed)
        sink: List[Any] = []
        wrapped = _recording_send(send, sink)
        for concurrency in ladder:
            stage = await run_stage(
                wrapped,
                specs,
                sla,
                qps=qps,
                duration_s=duration_s,
                concurrency=int(concurrency),
            )
            rows.append(ReuseRow(reuse=level, concurrency=int(concurrency), stage=stage))
        ttfts[level] = ok_ttfts(sink)
    return ReuseMatrix(rows=rows, ttfts=ttfts)


@dataclass(slots=True)
class ReuseVerdict:
    low: float
    high: float
    p50_low_ms: float
    p50_high_ms: float
    gain: float
    target: float
    passed: bool
    note: str


def aggregate_p50(matrix: ReuseMatrix, reuse: float) -> float:
    values = matrix.ttfts.get(float(reuse)) or []
    return percentile(values, 50) if values else 0.0


def reuse_gain(
    matrix: ReuseMatrix, *, low: float = 0.0, high: float = 0.9, target: float = TARGET_GAIN
) -> ReuseVerdict:
    """比对两档的聚合中位数。缺样本（一格都没成功）时不算通过，也不编数字。"""
    p50_low = aggregate_p50(matrix, low)
    p50_high = aggregate_p50(matrix, high)
    if p50_low <= 0 or p50_high <= 0:
        return ReuseVerdict(
            low=low,
            high=high,
            p50_low_ms=p50_low,
            p50_high_ms=p50_high,
            gain=0.0,
            target=target,
            passed=False,
            note="缺样本：两档至少各要一条成功请求才能比中位数（检查引擎是否在跑）",
        )
    gain = (p50_low - p50_high) / p50_low
    if gain >= target:
        note = (
            f"复用率 {_reuse_tag(low)}→{_reuse_tag(high)} 让 TTFT 中位数从 "
            f"{p50_low:.0f}ms 降到 {p50_high:.0f}ms（降 {gain:.1%}），达到 ≥{target:.0%} 的验收线"
        )
        return ReuseVerdict(low, high, p50_low, p50_high, gain, target, True, note)

    note = (
        f"复用率 {_reuse_tag(low)}→{_reuse_tag(high)} 只降了 {gain:.1%}"
        f"（{p50_low:.0f}ms → {p50_high:.0f}ms），未达 ≥{target:.0%}。可能原因："
        "① vLLM 启动没加 --enable-prefix-caching；"
        "② 共享前缀不是逐字节相同（prompt 模板里掺了时间戳/请求 id）；"
        "③ 前缀只有 800 token，命中省下的 prefill 相对整条请求太小；"
        "④ 并发太低，TTFT 由排队而非 prefill 主导。"
        "先看 vllm:prefix_cache_hit_rate，再决定是调实验还是改结论"
    )
    return ReuseVerdict(low, high, p50_low, p50_high, gain, target, False, note)


def _parse_levels(raw: str) -> Tuple[float, ...]:
    values = tuple(float(x) for x in raw.split(",") if x.strip())
    if not values:
        raise ValueError("--reuse 不能为空")
    for value in values:
        if not 0.0 <= value <= 1.0:
            raise ValueError(f"复用率必须在 [0, 1]，得到 {value}")
    return values


def _parse_ladder(raw: str) -> Tuple[int, ...]:
    values = tuple(int(x) for x in raw.split(",") if x.strip())
    if not values:
        raise ValueError("--concurrency 不能为空")
    for value in values:
        if value <= 0:
            raise ValueError(f"并发必须为正，得到 {value}")
    return values


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="bench.run_prefix", description="T8 前缀缓存三档对照")
    p.add_argument("--base-url", default=os.getenv("VLLM_BASE_URL", "http://127.0.0.1:8000"))
    p.add_argument("--model", default=os.getenv("VLLM_MODEL", "Qwen2.5-32B-Instruct-AWQ"))
    p.add_argument("--api-key", default=os.getenv("VLLM_API_KEY", ""))
    p.add_argument("--tier", choices=sorted(SLA_TIERS), default="standard")
    p.add_argument("--reuse", default=",".join(_reuse_tag(x) for x in REUSE_LEVELS))
    p.add_argument("--concurrency", default=",".join(str(x) for x in CONCURRENCY_LADDER))
    p.add_argument("--duration", type=float, default=DEFAULT_DURATION_S, help="每格持续秒数")
    p.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p.add_argument("--n", type=int, default=DEFAULT_POOL, help="请求池大小")
    p.add_argument("--qps", type=float, default=UNTHROTTLED_QPS, help="节流上限，默认不限")
    p.add_argument("--results", default=str(RESULTS))
    p.add_argument("--dry-run", action="store_true", help="只打印机时与输出路径，不发请求")
    return p.parse_args(argv)


def _plan(levels: Sequence[float], ladder: Sequence[int], duration_s: float, results: Path) -> str:
    cells = len(levels) * len(ladder)
    minutes = cells * duration_s / 60.0
    lines = [
        f"复用率档位：{', '.join(_reuse_tag(x) for x in levels)}",
        f"并发阶梯：{', '.join(str(x) for x in ladder)}",
        f"格子数：{cells} 格 × {duration_s:g}s ≈ {minutes:.0f} 分钟机时（不含加载与冷却）",
        f"输出：{results / 'E1-3__reuse<R>.csv'}",
        "前提：引擎已加 --enable-prefix-caching，且共享前缀逐字节一致",
        "口径：单租户实验环境（跨租户隔离不在本轮范围，见台账 C6）",
    ]
    return "\n".join(lines)


async def _run(args: argparse.Namespace) -> int:
    from bench.client.stream import ClientConfig, StreamClient
    from bench.probe import probe_engine
    from bench.profiles.reuse import ReuseProfile

    levels = _parse_levels(args.reuse)
    ladder = _parse_ladder(args.concurrency)
    results = Path(args.results)
    if args.dry_run:
        print(_plan(levels, ladder, args.duration, results))
        return 0

    cfg = ClientConfig(args.base_url, args.model, api_key=args.api_key)
    await probe_engine(cfg)

    client = StreamClient(cfg)
    await client.start()
    try:
        matrix = await run_reuse_matrix(
            client.one,
            sla=SLA_TIERS[args.tier],
            profile_factory=ReuseProfile,
            reuse_levels=levels,
            ladder=ladder,
            duration_s=args.duration,
            seed=args.seed,
            pool_size=args.n,
            qps=args.qps,
        )
    finally:
        await client.close()

    for level in levels:
        path = write_reuse_csv(reuse_csv_path(results, level), matrix.rows_for(level))
        print(f"[run_prefix] 写了 {path}（{len(matrix.rows_for(level))} 行）")

    verdict = reuse_gain(matrix, low=min(levels), high=max(levels))
    print("\n" + "=" * 60)
    print(verdict.note)
    print("=" * 60)
    # 不达验收不是错误：这是实验结果，交报告的人要解释它。
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        print("[run_prefix] 手动中断")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
