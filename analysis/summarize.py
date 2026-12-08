"""T6 汇总：每格一份 jsonl → 一行 summary.csv。

为什么要单独一层而不是让 run_grid 顺手写 CSV：
    1. 汇总必须能从**已有文件**重算 —— 网格跑 5 小时，中途改了图的口径不该重跑压测；
    2. summary.csv 是 T7 出图的唯一输入，它的列名是对外契约（计划点名的 11 列），
       所以形状在这里定义一次，run_grid 只负责落原始数字；
    3. 断点续跑（resume）让「哪些格已收口」只由文件决定，汇总读的也是文件，
       两处同源，不会出现「内存里 12 格、盘上 9 格」的错位。

诚实原则：没测到的数字写空值，不写 0。0 会被画成「延迟为零」，空值才是「这格没跑完」。
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from bench.matrix import Cell, read_cell_rows

PathLike = Union[str, Path]

# 计划点名的 11 列，顺序即契约：图表与报告按列名取值，不按下标。
SUMMARY_COLUMNS: Tuple[str, ...] = (
    "exp",
    "seqs",
    "btok",
    "sla",
    "qps",
    "throughput_req_s",
    "throughput_tok_s",
    "ttft_p95",
    "tpot_p95",
    "error_rate",
    "passed",
)

DEFAULT_RESULTS = Path("bench/results")
DEFAULT_OUT = Path("bench/results/summary.csv")


def load_finals(results_dir: PathLike) -> List[Dict[str, Any]]:
    """收集所有格子的 final 行。

    只认 `final: true`：阶梯的中间行与探针行都不是「这一格的结论」。
    坏行跳过（半行说明崩溃发生过，但之前写下的数字依然有效）。
    """
    root = Path(results_dir)
    if not root.exists():
        raise FileNotFoundError(f"结果目录不存在: {root}（先跑 bash scripts/grid.sh）")

    finals: List[Dict[str, Any]] = []
    for path in sorted(root.glob("*.jsonl")):
        if path.name == "summary.csv":
            continue
        for row in read_cell_rows(path):
            if row.get("final") is True:
                finals.append(row)
    return finals


def _coordinates(row: Mapping[str, Any]) -> Tuple[int, int]:
    def _int(value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    return (_int(row.get("seqs")), _int(row.get("btok")))


def to_summary_row(final: Mapping[str, Any]) -> Dict[str, Any]:
    """按契约列截取。多余字段（profile/tiers/error）留给原始 jsonl，不进 CSV。"""
    return {col: final.get(col) for col in SUMMARY_COLUMNS}


def _number(value: Any) -> Optional[float]:
    """宽容转浮点：空、None、非数字一律 None（不把「没数」当 0）。"""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def best_cell(finals: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """SLA 内的最优格：通过判定的格里吞吐最大；同分取 `seqs` 更小的那个。

    为什么把判据写进代码而不是留给人眼扫 CSV：
        - 这个格子会被写进容量承诺（实验报告 §14），口径必须能被第三方复算；
        - 同吞吐取更小的批，是因为更小的批意味着更短的排队与更稳的尾延迟，
          吞吐已经打平，这时选更保守的旋钮；
        - 只用 `passed is True` 的行：空值/失败格的吞吐可能是 None，
          让 None 参与比较，会让「没跑完」看起来像「跑赢了」。
    """
    usable = []
    for row in finals:
        if row.get("passed") is not True:
            continue
        through = _number(row.get("throughput_tok_s"))
        if through is None:
            continue
        usable.append((row, through))
    if not usable:
        return None
    row, _ = min(usable, key=lambda pair: (-pair[1], _number(pair[0].get("seqs")) or 0.0))
    return dict(row)


def _check_unique(finals: Sequence[Mapping[str, Any]]) -> None:
    seen: Dict[Tuple[int, int], str] = {}
    for row in finals:
        key = _coordinates(row)
        if key in seen:
            raise ValueError(
                f"网格结果重复：坐标 seqs={key[0]},btok={key[1]} 出现了两次"
                f"（{seen[key]} 与 {row.get('exp')}）——同一格跑了两轮，拐点归谁说不清"
            )
        seen[key] = str(row.get("exp") or "?")


def write_summary(results_dir: PathLike, out_path: PathLike) -> int:
    """写 CSV，返回行数。无数据时抛错而不是写出空表。"""
    finals = load_finals(results_dir)
    if not finals:
        raise ValueError(
            f"{results_dir} 里没有任何 final 行（先跑 bash scripts/grid.sh 再汇总）"
        )
    _check_unique(finals)

    rows = sorted((to_summary_row(f) for f in finals), key=lambda r: _coordinates(r))

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(SUMMARY_COLUMNS), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="analysis.summarize",
        description="把网格每格的 jsonl 汇总成 summary.csv（T6 出图的唯一输入）",
    )
    p.add_argument("--results", default=str(DEFAULT_RESULTS), help="网格结果目录")
    p.add_argument("--out", default=str(DEFAULT_OUT), help="汇总 CSV 路径")
    p.add_argument("--best", action="store_true", help="打印 SLA 内最优格（容量承诺口径）")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        count = write_summary(args.results, args.out)
    except FileNotFoundError as exc:
        print(f"[summarize] {exc}", file=sys.stderr)
        print("[summarize] 需要先跑网格：bash scripts/grid.sh", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"[summarize] {exc}", file=sys.stderr)
        print(f"[summarize] 没有写出 {args.out}（空表会被出图环节当成「跑了但全没过」）", file=sys.stderr)
        return 2
    print(f"[summarize] {count} 格 → {args.out}")
    if args.best:
        best = best_cell(load_finals(args.results))
        if best is None:
            print("[summarize] 没有通过的格，容量承诺无从谈起（先看 error_rate）")
        else:
            print(
                f"[summarize] SLA 内最优格：seqs={best.get('seqs')} btok={best.get('btok')} "
                f"qps={best.get('qps')} throughput={best.get('throughput_tok_s')} tok/s"
            )
    return 0


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    raise SystemExit(main())
