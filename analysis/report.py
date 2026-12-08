"""把压测阶梯与成本模型渲染成可直接贴进手册的 Markdown。

两个设计取向，都是被真实场景逼出来的：

1. **没有数据就明说**。空白表格会被读者当成「跑通了但没数」，而真实情况往往是
   「压根没跑」。所以空输入返回的是操作指引，不是一张空表。
2. **判定要能自证**。每个越界档位都把原始违约理由抄进表里，复核的人不必回头翻
   JSONL 才知道为什么这一档没过。
"""
from __future__ import annotations

import argparse
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from analysis.cost_model import CostInputs, breakeven_tok_s, mfu_decode, three_ways

PathLike = Union[str, Path]


@dataclass(frozen=True, slots=True)
class StageRow:
    """压测阶梯里的一档，字段与 `bench.stage.StageResult.as_row()` 对齐。"""

    qps: float
    completed: int
    ttft_p95_ms: float
    tpot_p95_ms: float
    error_rate: float
    passed: bool
    violations: str = ""


def _row_from_dict(payload: Dict[str, Any]) -> Optional[StageRow]:
    try:
        return StageRow(
            qps=float(payload["qps"]),
            completed=int(payload.get("completed", 0)),
            ttft_p95_ms=float(payload.get("ttft_p95_ms", 0.0)),
            tpot_p95_ms=float(payload.get("tpot_p95_ms", 0.0)),
            error_rate=float(payload.get("error_rate", 0.0)),
            passed=bool(payload.get("passed", False)),
            violations=str(payload.get("violations") or ""),
        )
    except (KeyError, TypeError, ValueError):
        return None


def load_rows(path: PathLike) -> List[StageRow]:
    """读阶梯 JSONL，按 QPS 升序。

    跳过坏行与**截断的最后一行**：压测进程被 kill 时末尾往往是半个 JSON，
    读的时候报错就等于把前面几十档的有效数据一起丢了。
    """
    p = Path(path)
    if not p.exists():
        return []

    rows: List[StageRow] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        row = _row_from_dict(payload)
        if row is not None:
            rows.append(row)

    rows.sort(key=lambda r: r.qps)
    return rows


def knee(rows: Sequence[StageRow]) -> float:
    """最后一个仍满足 SLA 的 QPS；全不通过返回 0.0（不拿第一档充数）。"""
    passing = [r.qps for r in rows if r.passed]
    return max(passing) if passing else 0.0


def knee_table(rows: Sequence[StageRow]) -> str:
    if not rows:
        return "> 尚无压测数据：先跑 `bash scripts/bench.sh` 生成 `bench/results/*.jsonl`。\n"

    lines = [
        "| QPS | 完成 | TTFT p95 (ms) | TPOT p95 (ms) | 错误率 | 判定 |",
        "|---:|---:|---:|---:|---:|:---|",
    ]
    for r in rows:
        verdict = "通过" if r.passed else f"越界：{r.violations or '未知原因'}"
        lines.append(
            f"| {r.qps:g} | {r.completed} | {r.ttft_p95_ms:.1f} | "
            f"{r.tpot_p95_ms:.1f} | {r.error_rate:.2%} | {verdict} |"
        )
    return "\n".join(lines) + "\n"


def cost_table(
    inputs: CostInputs,
    *,
    api_price_per_million: float,
    utilisation: float = 1.0,
) -> str:
    """三种成本口径并排，外加 MFU 与盈亏平衡点。"""
    ways = three_ways(inputs)
    mfu = mfu_decode(inputs.tok_s)
    breakeven = breakeven_tok_s(inputs.gpu_price_per_hour, api_price_per_million)

    def at_utilisation(value: float) -> float:
        return value / utilisation

    lines = [
        "| 口径 | 单价（元/百万 token） | 说明 |",
        "|---|---:|:---|",
        f"| 仅输出 | {at_utilisation(ways['output_only']):.2f} | 只按 output 计费，最贵 |",
        f"| 输入+输出 | {at_utilisation(ways['in_out']):.2f} | 按总 token 平摊 |",
        f"| 加权 1:4 | {at_utilisation(ways['weighted']):.2f} | 输出权重 4，贴近商用 API 计价 |",
        "",
        f"- 前提：{inputs.tok_s:g} tok/s、GPU {inputs.gpu_price_per_hour:g} 元/卡时、"
        f"输出占比 {inputs.ratio_out:.0%}、利用率 {utilisation:.0%}",
        f"- 单 token 算力效率 MFU ≈ {mfu:.2%}（decode 受访存带宽限制，10% 量级属正常）",
        f"- 与 API（{api_price_per_million:g} 元/百万）的盈亏平衡吞吐：**{breakeven:.2f} tok/s**",
    ]
    return "\n".join(lines) + "\n"


def build_report(
    *,
    stage_rows: Sequence[StageRow],
    inputs: CostInputs,
    api_price_per_million: float,
    utilisation: float = 1.0,
    title: str = "容量与成本报告",
) -> str:
    k = knee(stage_rows)
    if k:
        verdict = (
            f"拐点 **{k:g} QPS**：这是最后一个仍满足 SLA 的档位，"
            "再往上延迟开始越界。"
        )
    else:
        verdict = "尚未形成拐点（没有数据，或所有档位都越界）。"

    parts = [
        f"# {title}",
        "",
        f"> 阶梯点数：{len(stage_rows)}；判定依据：TTFT/TPOT 的 p95 与错误率（≤1%）。",
        "",
        "## 1. 容量与拐点",
        "",
        knee_table(stage_rows),
        "",
        verdict,
        "",
        "## 2. 单位成本",
        "",
        cost_table(
            inputs,
            api_price_per_million=api_price_per_million,
            utilisation=utilisation,
        ),
    ]
    return "\n".join(parts)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="把 bench/results 里的阶梯 JSONL 渲染成 Markdown 报告"
    )
    parser.add_argument(
        "--input",
        default="bench/results/stage.jsonl",
        help="阶梯结果 JSONL（默认 bench/results/stage.jsonl）",
    )
    parser.add_argument("--title", default="容量与成本报告")
    parser.add_argument(
        "--tok-s",
        type=float,
        default=_env_float("MEASURED_TOK_S", 500.0),
        help="实测稳定吞吐 tok/s；拐点已知时用它，否则用拐点下的输出速率",
    )
    parser.add_argument(
        "--gpu-price",
        type=float,
        default=_env_float("A100_HOURLY_PRICE", 15.0),
        help="GPU 每小时价格（元），默认读 A100_HOURLY_PRICE",
    )
    parser.add_argument(
        "--api-price",
        type=float,
        default=_env_float("VENDOR_API_PRICE_IN", 10.0),
        help="对标 API 每百万 token 价格（元），默认读 VENDOR_API_PRICE_IN",
    )
    parser.add_argument("--ratio-out", type=float, default=0.25)
    parser.add_argument(
        "--utilisation",
        type=float,
        default=_env_float("GPU_UTILISATION", 1.0),
        help="压测期间平均利用率（0~1）；用峰值算会低估成本 3~10 倍",
    )
    parser.add_argument("--out", default="", help="输出文件；留空打印到 stdout")
    args = parser.parse_args(argv)

    rows = load_rows(args.input)
    inputs = CostInputs(
        gpu_price_per_hour=args.gpu_price,
        tok_s=args.tok_s,
        ratio_out=args.ratio_out,
    )
    text = build_report(
        stage_rows=rows,
        inputs=inputs,
        api_price_per_million=args.api_price,
        utilisation=args.utilisation,
        title=args.title,
    )

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"已写入 {args.out}（{len(rows)} 个阶梯点）")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
