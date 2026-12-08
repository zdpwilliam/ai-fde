"""T6: 网格配置加载（决策 C4 的标准档 12 格）。

为什么配置要单独成模块：
    grid.yaml 是「机时预算」的唯一载体 —— 4 档 seqs × 3 档 batched = 12 格，
    每格「重启容器 + 阶梯加压」约 25 分钟。少写一档不会报错，只会安静地少跑一组，
    等报告出来才发现「有数字但不成矩阵」；profile / SLA 名字打错则更惨：
    要跑到第 3 格才发现每一格都在压错负载。所以加载时就校验完，再交给执行器。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import yaml

from bench.matrix import Cell, grid_cell_path, plan_grid
from bench.profiles import PROFILES
from bench.sla import SLA_TIERS

DEFAULT_GRID = Path("bench/matrix/grid.yaml")
PathLike = Union[str, Path]

# 改这两项必须重启 vLLM —— 与 deploy/docker-compose.yml 里的 env 名保持一致，
# 换名字会让 12 格静默跑成同一格（compose 里读不到就退到默认值）。
COMPOSE_SEQS_KEY = "MAX_NUM_SEQS"
COMPOSE_BTOK_KEY = "MAX_NUM_BATCHED_TOKENS"


@dataclass(frozen=True, slots=True)
class GridConfig:
    exp: str
    profile: str
    sla: str
    tiers: Tuple[float, ...]
    duration_s: float
    concurrency: int
    n: int
    seed: int
    cells: Tuple[Cell, ...]

    def cell_path(self, out_dir: PathLike, cell: Cell) -> Path:
        return grid_cell_path(out_dir, self.exp, cell)


def _need(doc: Mapping[str, Any], key: str, path: Path) -> Any:
    if key not in doc or doc[key] is None:
        raise ValueError(f"grid.yaml 缺少必需字段 {key!r}（{path}）")
    return doc[key]


def _positive_number(doc: Mapping[str, Any], key: str, path: Path) -> float:
    value = _need(doc, key, path)
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{key} 必须是数字，得到 {value!r}（{path}）") from None
    if num <= 0:
        raise ValueError(f"{key} 必须为正，得到 {num}（{path}）")
    return num


def _positive_int(doc: Mapping[str, Any], key: str, path: Path, default: int) -> int:
    if key not in doc or doc[key] is None:
        return default
    try:
        num = int(doc[key])
    except (TypeError, ValueError):
        raise ValueError(f"{key} 必须是整数，得到 {doc[key]!r}（{path}）") from None
    if num <= 0:
        raise ValueError(f"{key} 必须为正，得到 {num}（{path}）")
    return num


def _int_list(doc: Mapping[str, Any], key: str, path: Path) -> List[int]:
    raw = _need(doc, key, path)
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{key} 必须是列表，得到 {type(raw).__name__}（{path}）")
    out: List[int] = []
    for item in raw:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            raise ValueError(f"{key} 里有非整数项 {item!r}（{path}）") from None
    if not out:
        raise ValueError(f"{key} 不能为空（{path}）")
    if any(v <= 0 for v in out):
        raise ValueError(f"{key} 必须全为正，得到 {out}（{path}）")
    return out


def _tiers(doc: Mapping[str, Any], path: Path) -> Tuple[float, ...]:
    raw = _need(doc, "qps", path)
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError(f"qps 必须是升序的非空列表（{path}）")
    tiers: List[float] = []
    for item in raw:
        try:
            num = float(item)
        except (TypeError, ValueError):
            raise ValueError(f"qps 里有非数字项 {item!r}（{path}）") from None
        if num <= 0:
            raise ValueError(f"qps 必须全为正，得到 {num}（{path}）")
        tiers.append(num)
    if tiers != sorted(tiers):
        raise ValueError(f"qps 必须升序（阶梯要能读出「从哪一档开始崩」）：{tiers}（{path}）")
    return tuple(tiers)


def load_grid(path: PathLike = DEFAULT_GRID) -> GridConfig:
    """读 grid.yaml 并展开成 12 个坐标。配置错了就在这里抛，不等到第 9 格。"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"网格配置不存在: {p}")

    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"grid.yaml 解析失败（{p}）: {exc}") from exc

    if not isinstance(doc, Mapping):
        raise ValueError(f"grid.yaml 顶层必须是映射（key: value），得到 {type(doc).__name__}（{p}）")

    exp = str(_need(doc, "exp", p)).strip()
    if not exp:
        raise ValueError(f"exp 不能为空（{p}）")

    profile = str(_need(doc, "profile", p)).strip()
    if profile not in PROFILES:
        raise ValueError(
            f"未知 profile {profile!r}（{p}）；可用: {sorted(PROFILES)}"
        )

    sla = str(_need(doc, "sla", p)).strip()
    if sla not in SLA_TIERS:
        raise ValueError(f"未知 sla {sla!r}（{p}）；可用: {sorted(SLA_TIERS)}")

    seqs = _int_list(doc, "max_num_seqs", p)
    btok = _int_list(doc, "max_num_batched_tokens", p)
    cells = tuple(plan_grid(seqs, btok))

    return GridConfig(
        exp=exp,
        profile=profile,
        sla=sla,
        tiers=_tiers(doc, p),
        duration_s=_positive_number(doc, "duration_s", p),
        concurrency=_positive_int(doc, "concurrency", p, default=64),
        n=_positive_int(doc, "n", p, default=2000),
        seed=_positive_int(doc, "seed", p, default=20261202),
        cells=cells,
    )


def compose_env(cell: Cell) -> Dict[str, str]:
    """每格的参数靠环境变量传给 compose —— 键名与 deploy/docker-compose.yml 严格一致。"""
    return {
        COMPOSE_SEQS_KEY: str(cell.max_num_seqs),
        COMPOSE_BTOK_KEY: str(cell.max_num_batched_tokens),
    }
