"""T9 BF16 TP=2 对照（决策 B3 / B5）。

    python -m bench.run_bf16 --dry-run                  # 先看要跑多久
    python -m bench.run_bf16                            # 默认 8001 那台（compose.bf16.yml）
    python -m bench.run_bf16 --qps 8 --duration 300
    python -m bench.run_bf16 --baseline bench/results/sweep-standard.jsonl

为什么要有这台对照：
    「BF16 精度更好但更慢、更吃卡」是常识，不是证据。报告里要能写出「同样 standard 档、
    同样 qps 下，TTFT 中位数是 AWQ 的几倍、单卡吞吐是几分之一」，才叫对照。

口径：
    - 只跑一个 qps 点（同 standard 档），不铺阶梯：BF16 的价值在质量与合规，
      不在「它也能跑多高」。铺阶梯会把机时花在已知结论上。
    - 497/500 项单测不碰 GPU：send 可注入，本模块离线可测。
    - 没有基线（AWQ 那轮没跑过）时**不编造对照**：只写 BF16 行，并明说缺哪份文件。
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from bench.sla import SLA_TIERS
from bench.stage import StageResult, run_stage

RESULTS = Path(__file__).resolve().parent / "results"
BF16_CSV = "E1-4__bf16.csv"
DEFAULT_BASELINE = RESULTS / "sweep-standard.jsonl"
# BF16 未量化 32B 的默认模型名；只在 --model 没给且 /models 也没读到时才用
DEFAULT_MODEL = "Qwen2.5-32B-Instruct"

COLUMNS = (
    "variant",
    "qps",
    "achieved_qps",
    "ttft_p50_ms",
    "tpot_p95_ms",
    "error_rate",
    "passed",
    "tok_s",
)
VARIANT_BF16 = "bf16-tp2"


def bf16_row(stage: StageResult, *, variant: str = VARIANT_BF16, qps: Optional[float] = None) -> Dict[str, Any]:
    """一行对照数据。variant 进列而不是进文件名：将来若要 awq 同表并存，不必再改读者。"""
    return {
        "variant": variant,
        "qps": float(stage.qps if qps is None else qps),
        "achieved_qps": round(stage.achieved_qps, 2),
        "ttft_p50_ms": round(stage.ttft_p50_ms, 1),
        "tpot_p95_ms": round(stage.report.tpot_p95_ms, 1),
        "error_rate": round(stage.report.error_rate, 4),
        "passed": stage.report.passed,
        "tok_s": round(stage.tok_s, 2),
    }


def write_bf16_csv(path: Path | str, rows: Sequence[Dict[str, Any]]) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(COLUMNS)
        for row in rows:
            writer.writerow([row[col] for col in COLUMNS])
    return out


def load_baseline(path: Path | str) -> List[Dict[str, Any]]:
    """读 AWQ 那轮的 sweep jsonl。坏行跳过 —— 一行脏数据不该让整轮对照作废。"""
    rows: List[Dict[str, Any]] = []
    file = Path(path)
    if not file.exists():
        return rows
    for line in file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and "qps" in row and "ttft_p50_ms" in row:
            rows.append(row)
    return rows


def _closest(rows: Sequence[Dict[str, Any]], qps: float) -> Optional[Dict[str, Any]]:
    """挑 qps 最接近的基线行：对照要尽量同负载，差太远就没有可比性。"""
    if not rows:
        return None
    return min(rows, key=lambda r: abs(float(r.get("qps", 0.0)) - qps))


@dataclass(slots=True)
class Comparison:
    qps: float
    baseline_qps: Optional[float]
    ttft_ratio: Optional[float]
    tpot_ratio: Optional[float]
    tok_s_ratio: Optional[float]
    passed: bool
    note: str


def compare_with_awq(
    bf16: Dict[str, Any],
    baseline_rows: Sequence[Dict[str, Any]],
    *,
    qps: Optional[float] = None,
    tolerance: float = 0.25,
) -> Comparison:
    """同 qps 下 BF16 相对 AWQ 的倍数。

    tolerance 只是**可比性**判定：基线里没有 ±25% 以内的点，就不硬凑一个远处的点来比。
    """
    target = float(bf16["qps"] if qps is None else qps)
    row = _closest(baseline_rows, target)
    if row is None:
        return Comparison(
            qps=target,
            baseline_qps=None,
            ttft_ratio=None,
            tpot_ratio=None,
            tok_s_ratio=None,
            passed=False,
            note=(
                "没有 AWQ 基线可对：先跑一行同档数据，"
                f"例如 bash scripts/bench.sh --tier standard --qps {target:g} --out {DEFAULT_BASELINE}"
            ),
        )

    base_qps = float(row.get("qps", 0.0))
    ttft = float(row.get("ttft_p50_ms") or 0.0)
    tpot = float(row.get("tpot_p95_ms") or 0.0)
    tok_s = float(row.get("throughput_tok_s") or 0.0)
    comparable = abs(base_qps - target) / max(target, 1e-9) <= tolerance

    def ratio(ours: float, theirs: float) -> Optional[float]:
        return round(ours / theirs, 2) if theirs > 0 else None

    ttft_ratio = ratio(float(bf16["ttft_p50_ms"]), ttft)
    tpot_ratio = ratio(float(bf16["tpot_p95_ms"]), tpot)
    tok_s_ratio = ratio(float(bf16["tok_s"]), tok_s)

    if not comparable:
        note = (
            f"基线最近的点是 qps={base_qps:g}，离本次 {target:g} 超过 {tolerance:.0%}，"
            "倍数仅供参考，不作结论"
        )
    else:
        parts = []
        if ttft_ratio is not None:
            parts.append(f"TTFT 中位数是 AWQ 的 {ttft_ratio:.2f} 倍")
        if tpot_ratio is not None:
            parts.append(f"TPOT P95 是 {tpot_ratio:.2f} 倍")
        if tok_s_ratio is not None:
            parts.append(f"单卡吞吐是 {tok_s_ratio:.2f} 倍")
        note = f"qps={base_qps:g} 同负载对照：" + "，".join(parts) if parts else "基线缺延迟/吞吐字段"

    return Comparison(
        qps=target,
        baseline_qps=base_qps,
        ttft_ratio=ttft_ratio,
        tpot_ratio=tpot_ratio,
        tok_s_ratio=tok_s_ratio,
        passed=bool(bf16.get("passed")) and comparable,
        note=note,
    )


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="bench.run_bf16", description="T9 BF16 TP=2 对照")
    p.add_argument(
        "--base-url",
        default=os.getenv("BF16_BASE_URL", "http://127.0.0.1:8001"),
        help="BF16 实例地址（compose.bf16.yml 把 8001 映射到容器 8000）",
    )
    p.add_argument("--model", default=os.getenv("BF16_MODEL", DEFAULT_MODEL))
    p.add_argument("--api-key", default=os.getenv("VLLM_API_KEY", ""))
    p.add_argument("--tier", choices=sorted(SLA_TIERS), default="standard")
    p.add_argument("--qps", type=float, default=8.0, help="单点 qps，默认取 standard 档中段")
    p.add_argument("--duration", type=float, default=300.0)
    p.add_argument("--concurrency", type=int, default=32)
    p.add_argument("--n", type=int, default=2000)
    p.add_argument("--seed", type=int, default=20261202)
    p.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    p.add_argument("--out", default=str(RESULTS / BF16_CSV))
    p.add_argument("--dry-run", action="store_true", help="只打印预算与前提，不发请求")
    return p.parse_args(argv)


def _plan(args: argparse.Namespace) -> str:
    minutes = args.duration / 60.0
    return "\n".join(
        [
            f"目标：{args.base_url}（BF16 TP=2，模型 {args.model}）",
            f"档位：{args.tier} 单点 qps={args.qps:g} × {args.duration:g}s ≈ {minutes:.0f} 分钟机时",
            f"对照基线：{args.baseline}",
            f"输出：{args.out}",
            "前提：两张卡空闲（AWQ 实例必须先关，每卡 0.90 显存抢不动）；"
            "已完成离线导入 Qwen2.5-32B-Instruct 权重",
            "口径：BF16 的价值在质量与合规，不在「它也能跑多高」——只跑一个 qps 点",
        ]
    )


async def _run(args: argparse.Namespace) -> int:
    from bench.client.stream import ClientConfig, StreamClient
    from bench.probe import probe_engine
    from bench.profiles import get_profile

    if args.dry_run:
        print(_plan(args))
        return 0

    cfg = ClientConfig(args.base_url, args.model, api_key=args.api_key)
    await probe_engine(cfg, hint="docker compose -f deploy/compose.bf16.yml up -d")

    specs = get_profile("realistic").sample(args.n, seed=args.seed)
    client = StreamClient(cfg)
    await client.start()
    try:
        stage = await run_stage(
            client.one,
            specs,
            SLA_TIERS[args.tier],
            qps=args.qps,
            duration_s=args.duration,
            concurrency=args.concurrency,
        )
    finally:
        await client.close()
    row = bf16_row(stage)

    out = write_bf16_csv(args.out, [row])
    print(f"[run_bf16] 写了 {out}（1 行，variant={row['variant']}）")
    print(
        f"[run_bf16] TTFT_p50={row['ttft_p50_ms']}ms  TPOT_p95={row['tpot_p95_ms']}ms  "
        f"吞吐={row['tok_s']} tok/s  SLA={args.tier} {'通过' if row['passed'] else '未通过'}"
    )

    baseline = load_baseline(args.baseline)
    comparison = compare_with_awq(row, baseline)
    print("\n" + "=" * 60)
    print(comparison.note)
    if comparison.ttft_ratio is not None:
        print(
            f"倍数：TTFT×{comparison.ttft_ratio}  TPOT×{comparison.tpot_ratio}  "
            f"吞吐×{comparison.tok_s_ratio}"
        )
    print("=" * 60)
    # 对照差异是实验结论，不是错误：不通过也不改退出码
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        print("[run_bf16] 手动中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
