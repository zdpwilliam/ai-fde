"""T7：把压测数字画成六张图。

图的职责是让人**一眼看出趋势**，所以这里刻意不做「缺数据就补 0」这种体面处理：
缺哪份数据就跳过哪张图并打印原因（`[plots] 跳过 …`），任何一张空图都比没有图更坏——
空图会被当成「跑出来是 0」。

数据入口只有两个，且都不在本模块里另写一份解析：
  - `bench/results/summary.csv`（`analysis/summarize.py` 的产物，11 列固定）
  - `bench/results/*-sweep.jsonl` 与 `E1-1__seqs*__btok*.jsonl`（压测原样落盘的行，
    容错读取复用 `bench.matrix.read_cell_rows`）
"""

from __future__ import annotations

import json
import os
from argparse import ArgumentParser, Namespace
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")  # 必须在 pyplot 之前：无显示环境（CI / SSH / 定时任务）也要出图
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib import font_manager  # noqa: E402

#: 图上的中文标题需要 CJK 字体，matplotlib 自带的 DejaVu 没有中文字形。
#: 按「装了哪个用哪个」的顺序找，全都没有就退化成英文标签（在 `_label` 里兜底）。
_CJK_FONT_CANDIDATES = (
    "Microsoft YaHei", "SimHei", "Noto Sans CJK SC", "Source Han Sans SC",
    "WenQuanYi Zen Hei", "PingFang SC",
)


def _setup_fonts() -> Optional[str]:
    """挑一个能显中文的字体写进 rcParams，返回字体名；一个都没挑到返回 None。"""
    available = {f.name for f in font_manager.fontManager.ttflist}
    for name in _CJK_FONT_CANDIDATES:
        if name in available:
            plt.rcParams["font.sans-serif"] = [name, "DejaVu Sans"]
            plt.rcParams["axes.unicode_minus"] = False
            return name
    return None


CJK_FONT = _setup_fonts()

from analysis.cost_model import (  # noqa: E402
    QWEN_32B_PARAMS,
    CostInputs,
    mfu_decode,
    three_ways,
)
from bench.matrix import read_cell_rows  # noqa: E402
from bench.sla import SLA_TIERS  # noqa: E402

DEFAULT_RESULTS = Path("bench/results")
SUMMARY_NAME = "summary.csv"
SWEEP_PATTERNS = ("*-sweep.jsonl", "sweep-*.jsonl")
#: `scripts/prefix.sh` 写 `fixed-sweep.jsonl`（profile 在前），
#: `scripts/bench.sh` 写 `sweep-standard.jsonl`（档位在前）。两种都得认。
CELL_PATTERN = "E1-1__seqs*__btok*.jsonl"
REUSE_PATTERN = "E1-3__reuse*.csv"
DEFAULT_OUT = Path("bench/results/plots")
DEFAULT_GPU_PRICE = 15.0

#: 输出文件名固定 —— 报告与幻灯片按名字引用，改名字等于让旧报告指空。
PNG_FILES = {
    "throughput_vs_latency": "01_throughput_vs_latency.png",
    "grid_throughput": "02_grid_throughput.png",
    "cost_three_ways": "03_cost_three_ways.png",
    "mfu_curve": "04_mfu_curve.png",
    "prefix_reuse": "05_prefix_reuse.png",
    "memory_capacity": "06_memory_capacity.png",
}

#: MFU 曲线与成本曲线的吞吐范围（tok/s）。取自「A100 80G 单卡跑 32B-AWQ 可能的区间」，
#: 只是坐标轴范围，不参与任何计算。
TOK_S_RANGE = (1.0, 2000.0)


def _parse_float(value: object) -> Optional[float]:
    """CSV 单元格 → float。空串与脏值都返回 None。

    这条是硬规矩：`summary.csv` 里失败格写的是空串，把它当 0 画出来就是
    「延迟为零、吞吐为零」的假点，比不画更误导。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def load_summary(path: Path) -> List[dict]:
    """读 summary.csv，数值列转 float，`passed` 转 bool，失败格保持 None。"""
    if not path.exists():
        return []
    rows: List[dict] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines:
        return []
    header = [h.strip() for h in lines[0].split(",")]
    for line in lines[1:]:
        if not line.strip():
            continue
        cells = line.split(",")
        if len(cells) != len(header):
            continue
        row: dict = {}
        for key, raw in zip(header, cells):
            row[key] = _parse_float(raw) if key not in ("exp", "sla", "passed") else raw.strip()
        row["passed"] = str(row.get("passed", "")).strip().lower() == "true"
        rows.append(row)
    return rows


def load_sweep_rows(results_dir: Path) -> List[dict]:
    """读 sweep 结果，标签取自文件名（行里没有这两个字段）。

    `fixed-sweep.jsonl` → profile=`fixed`（`scripts/prefix.sh` 的命名）；
    `sweep-standard.jsonl` → tier=`standard`（`scripts/bench.sh` 的命名）。
    档位标签要留下：三个档位的 SLA 上限不同，混在一条 SLA 线里画就是错的。
    """
    rows: List[dict] = []
    if not results_dir.exists():
        return rows
    for pattern in SWEEP_PATTERNS:
        for path in sorted(results_dir.glob(pattern)):
            name = path.name
            if name.startswith("sweep-"):
                label, tier = name[len("sweep-"):-len(".jsonl")], name[len("sweep-"):-len(".jsonl")]
            else:
                label, tier = name[: -len("-sweep.jsonl")], None
            for row in read_cell_rows(path):
                if _parse_float(row.get("achieved_qps")) is None:
                    continue
                row = dict(row)
                row["profile"] = label
                row["tier"] = tier
                rows.append(row)
    return rows


def load_cells(results_dir: Path) -> List[dict]:
    """读网格每格 jsonl 里的探针行（`probe: true`），用于画「容量 vs 显存」。"""
    rows: List[dict] = []
    if not results_dir.exists():
        return rows
    for path in sorted(results_dir.glob(CELL_PATTERN)):
        for row in read_cell_rows(path):
            if not row.get("probe"):
                continue
            if _parse_float(row.get("gpu_used_mb")) is None:
                continue
            rows.append(row)
    return rows


def load_reuse(results_dir: Path) -> List[dict]:
    """读 T8 的复用率对照 CSV（`E1-3__reuse{R}.csv`）。没有就跑不了第 5 张图。"""
    rows: List[dict] = []
    if not results_dir.exists():
        return rows
    for path in sorted(results_dir.glob(REUSE_PATTERN)):
        reuse = _parse_float(path.stem.split("__reuse")[-1])
        if reuse is None:
            continue
        for line in path.read_text(encoding="utf-8").splitlines()[1:]:
            cells = [c.strip() for c in line.split(",")]
            if len(cells) < 3:
                continue
            ttft = _parse_float(cells[1])
            tpot = _parse_float(cells[2])
            if ttft is None:
                continue
            rows.append({"reuse": reuse, "qps": _parse_float(cells[0]) or 0.0,
                         "ttft_p50_ms": ttft, "tpot_p95_ms": tpot})
    return rows


def grid_matrix(rows: Sequence[Mapping[str, object]]) -> Tuple[List[int], List[int], Dict[Tuple[int, int], Optional[float]]]:
    """summary 行 → (seqs 列表, btok 列表, {(seqs,btok): 吞吐})。失败格值为 None。"""
    cells: Dict[Tuple[int, int], Optional[float]] = {}
    for row in rows:
        seqs = _parse_float(row.get("seqs"))
        btok = _parse_float(row.get("btok"))
        if seqs is None or btok is None:
            continue
        cells[(int(seqs), int(btok))] = _parse_float(row.get("throughput_tok_s"))
    return sorted({k[0] for k in cells}), sorted({k[1] for k in cells}), cells


def cost_curves(
    tok_s_values: Sequence[float],
    *,
    gpu_price_per_hour: float,
    ratio_out: float = 0.25,
    input_weight: float = 0.25,
) -> Dict[str, Dict[float, float]]:
    """三个口径各自的「吞吐 → 元/百万 token」曲线。"""
    points = sorted({float(v) for v in tok_s_values})
    if not points:
        raise ValueError("至少要给一个吞吐点（at least one tok/s value）")
    curves: Dict[str, Dict[float, float]] = {}
    for point in points:
        ways = three_ways(
            CostInputs(
                gpu_price_per_hour=gpu_price_per_hour,
                tok_s=point,
                ratio_out=ratio_out,
                input_weight=input_weight,
            )
        )
        for name, value in ways.items():
            curves.setdefault(name, {})[point] = value
    return curves


def mfu_curve(tok_s_values: Sequence[float], *, params: float = QWEN_32B_PARAMS) -> Dict[float, float]:
    """decode 的 MFU 随吞吐的曲线。横轴 tok/s，纵轴 0–1 的比值。"""
    points = sorted({float(v) for v in tok_s_values})
    if not points:
        raise ValueError("至少要给一个吞吐点（at least one tok/s value）")
    return {p: mfu_decode(p, params=params) for p in points}


# ---------------------------------------------------------------- 六张图


def plot_throughput_vs_latency(rows: Sequence[Mapping[str, object]], out_path: Path, *, sla: str = "standard") -> Path:
    """吞吐-延迟曲线：x=实际 QPS，y=TPOT P95，横线是对应档位的 SLA 上限。"""
    spec = SLA_TIERS[sla]
    fig, ax = plt.subplots(figsize=(7.2, 4.4))
    labels = sorted({str(r["profile"]) for r in rows})
    for label in labels:
        subset = [r for r in rows if str(r["profile"]) == label]
        xs = [_parse_float(r.get("achieved_qps")) for r in subset]
        ys = [_parse_float(r.get("tpot_p95_ms")) for r in subset]
        pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
        if not pairs:
            continue
        ax.plot([p[0] for p in pairs], [p[1] for p in pairs], marker="o", label=label)
    ax.axhline(spec.tpot_p95_ms, color="crimson", linestyle="--", linewidth=1.2,
               label=f"{sla} SLA {spec.tpot_p95_ms}ms")
    ax.set_xlabel("achieved QPS")
    ax.set_ylabel("TPOT P95 (ms)")
    ax.set_title("吞吐-延迟曲线（过线即违约）")
    ax.grid(alpha=0.3)
    ax.legend(fontsize=8)
    return _save(fig, out_path)


def plot_grid_throughput(rows: Sequence[Mapping[str, object]], out_path: Path) -> Path:
    """网格热力图：seqs × btok 的吞吐（tok/s）。失败格留空并标红 X。"""
    seqs, btok, cells = grid_matrix(rows)
    fig, ax = plt.subplots(figsize=(7.2, 4.2))
    values = [[cells.get((s, b), None) for s in seqs] for b in btok]
    masked = [[float("nan") if v is None else v for v in row] for row in values]
    image = ax.imshow(masked, aspect="auto", cmap="viridis", origin="lower")
    ax.set_xticks(range(len(seqs)), [str(s) for s in seqs])
    ax.set_yticks(range(len(btok)), [str(b) for b in btok])
    ax.set_xlabel("max_num_seqs")
    ax.set_ylabel("max_num_batched_tokens")
    ax.set_title("网格吞吐（tok/s）")
    for yi, b in enumerate(btok):
        for xi, s in enumerate(seqs):
            v = cells.get((s, b), None)
            if v is None:
                ax.text(xi, yi, "FAIL", ha="center", va="center", color="crimson", fontsize=9)
            else:
                ax.text(xi, yi, f"{v:.0f}", ha="center", va="center", color="white", fontsize=8)
    fig.colorbar(image, ax=ax, label="tok/s")
    return _save(fig, out_path)


def plot_cost_three_ways(out_path: Path, *, gpu_price_per_hour: float) -> Path:
    """成本三口径：同一条吞吐轴上三条线，差距就是「口径」本身。"""
    tok_values = [TOK_S_RANGE[0] * (TOK_S_RANGE[1] / TOK_S_RANGE[0]) ** (i / 12.0) for i in range(13)]
    curves = cost_curves(tok_values, gpu_price_per_hour=gpu_price_per_hour)
    fig, ax = plt.subplots(figsize=(7.2, 4.4))
    for name, series in curves.items():
        ax.loglog(sorted(series), [series[k] for k in sorted(series)], marker="o", label=name)
    ax.set_xlabel("吞吐 (tok/s)")
    ax.set_ylabel("元 / 百万 token")
    ax.set_title(f"成本三口径（GPU {gpu_price_per_hour:.0f} 元/小时）")
    ax.grid(alpha=0.3, which="both")
    ax.legend(fontsize=8)
    return _save(fig, out_path)


def plot_mfu_curve(out_path: Path, *, measured_tok_s: Sequence[float] = ()) -> Path:
    """decode MFU 随吞吐的曲线；有实测吞吐就补上标记点。"""
    tok_values = [TOK_S_RANGE[0] * (TOK_S_RANGE[1] / TOK_S_RANGE[0]) ** (i / 16.0) for i in range(17)]
    curve = mfu_curve(tok_values)
    fig, ax = plt.subplots(figsize=(7.2, 4.2))
    ax.semilogx(sorted(curve), [curve[k] for k in sorted(curve)], label="理论 MFU")
    marks = sorted({float(v) for v in measured_tok_s if float(v) > 0})
    if marks:
        ax.semilogx(marks, [mfu_decode(m) for m in marks], "o", label="实测吞吐点")
    ax.axhline(0, color="black", linewidth=0.6)
    ax.set_xlabel("吞吐 (tok/s)")
    ax.set_ylabel("MFU（0–1）")
    ax.set_title("decode MFU：低 MFU 是 KV cache 带宽的账，不是引擎差")
    ax.grid(alpha=0.3, which="both")
    ax.legend(fontsize=8)
    return _save(fig, out_path)


def plot_prefix_reuse(rows: Sequence[Mapping[str, object]], out_path: Path) -> Path:
    """前缀缓存复用率 vs TTFT P50：复用率越高，同样的排队下首字越快。"""
    reuse = sorted({float(r["reuse"]) for r in rows})
    fig, ax = plt.subplots(figsize=(7.2, 4.2))
    for value in reuse:
        subset = [r for r in rows if float(r["reuse"]) == value]
        pairs = [(_parse_float(r.get("qps")), _parse_float(r.get("ttft_p50_ms"))) for r in subset]
        pairs = [(x, y) for x, y in pairs if x is not None and y is not None]
        if not pairs:
            continue
        ax.plot([p[0] for p in pairs], [p[1] for p in pairs], marker="o", label=f"reuse={value:g}")
    ax.set_xlabel("请求 QPS")
    ax.set_ylabel("TTFT P50 (ms)")
    ax.set_title("前缀缓存复用率对照")
    ax.grid(alpha=0.3)
    ax.legend(fontsize=8)
    return _save(fig, out_path)


def plot_memory_capacity(rows: Sequence[Mapping[str, object]], out_path: Path) -> Path:
    """容量 vs 已用显存：加大 max_num_seqs 换吞吐，显存先顶到墙的那一格才是上限。"""
    points = []
    for row in rows:
        seqs = _parse_float(row.get("seqs"))
        used = _parse_float(row.get("gpu_used_mb"))
        btok = _parse_float(row.get("btok"))
        if seqs is None or used is None:
            continue
        points.append((int(seqs), float(used), int(btok) if btok else 0))
    fig, ax = plt.subplots(figsize=(7.2, 4.2))
    ax.plot([p[0] for p in points], [p[1] for p in points], marker="o", linestyle="none", label="已用显存")
    for seqs, used, btok in points:
        ax.annotate(f"btok={btok}", (seqs, used), textcoords="offset points", xytext=(4, 4), fontsize=7)
    ax.set_xlabel("max_num_seqs")
    ax.set_ylabel("已用显存 (MB)")
    ax.set_title("容量 vs 显存占用（越靠右越先撞墙）")
    ax.grid(alpha=0.3)
    ax.legend(fontsize=8)
    return _save(fig, out_path)


def _save(fig, out_path: Path) -> Path:  # type: ignore[no-untyped-def]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(out_path, dpi=144)
    plt.close(fig)  # 不关会在循环里攒出几十个 figure，内存涨得比画图还快
    return out_path


def render_all(
    *,
    results_dir: Path = DEFAULT_RESULTS,
    out_dir: Path = DEFAULT_OUT,
    sla: str = "standard",
    gpu_price_per_hour: Optional[float] = None,
) -> Dict[str, Path]:
    """能画的全画，画不了的打印原因。返回 {图名: 路径}。"""
    price = gpu_price_per_hour
    if price is None:
        price = _parse_float(os.environ.get("A100_HOURLY_PRICE")) or DEFAULT_GPU_PRICE
    summary = load_summary(results_dir / SUMMARY_NAME)
    sweep = load_sweep_rows(results_dir)
    cells = load_cells(results_dir)
    reuse = load_reuse(results_dir)

    written: Dict[str, Path] = {}
    skipped: List[str] = []
    # 一张数据都没有时，连成本/MFU 这两张「理论曲线」也不画：
    # 报告里的图必须能追到某次运行，纯理论图混进去会让人以为那轮压测跑过了。
    has_any = bool(summary or sweep or cells or reuse)

    def note(name: str, path: Path) -> None:
        written[name] = path
        print(f"[plots] {path.name} ← {name}")

    # 分档跑出来的 sweep 只取当前这档：三档 SLA 上限不同，混画会让人以为过了线
    usable = [r for r in sweep if r.get("tier") in (None, "", sla)]
    if usable:
        note("throughput_vs_latency",
             plot_throughput_vs_latency(usable, out_dir / PNG_FILES["throughput_vs_latency"], sla=sla))
    elif sweep:
        skipped.append(f"吞吐-延迟：只有别的档位（要 {sla}，用 --sla 换）")
    else:
        skipped.append(f"吞吐-延迟：缺 sweep 结果（先跑 bash scripts/bench.sh）")

    if summary:
        note("grid_throughput", plot_grid_throughput(summary, out_dir / PNG_FILES["grid_throughput"]))
    else:
        skipped.append(f"网格吞吐：缺 {SUMMARY_NAME}（先跑 bash scripts/grid.sh 与 analysis.summarize）")

    measured = [v for v in (_parse_float(r.get("throughput_tok_s")) for r in summary) if v]
    if has_any:
        note("cost_three_ways", plot_cost_three_ways(out_dir / PNG_FILES["cost_three_ways"],
                                                    gpu_price_per_hour=price))
        note("mfu_curve", plot_mfu_curve(out_dir / PNG_FILES["mfu_curve"], measured_tok_s=measured))
    else:
        skipped.append("成本三口径与 MFU：还没有任何压测数据（理论曲线不进报告）")

    if reuse:
        note("prefix_reuse", plot_prefix_reuse(reuse, out_dir / PNG_FILES["prefix_reuse"]))
    else:
        skipped.append(f"前缀缓存复用率：缺 {REUSE_PATTERN}（T8 还没跑）")

    if cells:
        note("memory_capacity", plot_memory_capacity(cells, out_dir / PNG_FILES["memory_capacity"]))
    else:
        skipped.append(f"显存容量：缺网格探针行（{CELL_PATTERN} 里 gpu_used_mb 为空）")

    for reason in skipped:
        print(f"[plots] 跳过 {reason}")
    return written


def build_parser() -> ArgumentParser:
    parser = ArgumentParser(description="T7：把压测结果画成六张 PNG")
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS, help="压测结果目录")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="PNG 输出目录")
    parser.add_argument("--sla", default="standard", choices=sorted(SLA_TIERS), help="画哪一档的 SLA 线")
    parser.add_argument("--gpu-price", type=float, default=None, help="GPU 每小时价格（元）")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args: Namespace = build_parser().parse_args(argv)
    written = render_all(
        results_dir=args.results,
        out_dir=args.out,
        sla=args.sla,
        gpu_price_per_hour=args.gpu_price,
    )
    if not written:
        print("[plots] 一张都没画成：先跑压测（bash scripts/bench.sh / grid.sh）", flush=True)
        return 2
    print(f"[plots] 出了 {len(written)} 张图 → {args.out}", flush=True)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())
