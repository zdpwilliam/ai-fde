"""SLA 判定与阶梯拐点（决策 C1 / C2）。

判定口径：
- TTFT p95 与 TPOT p95 都要低于阈值
- 失败请求不计入延迟分位（否则 0ms 会稀释 p95，制造假通过）
- 违约率必须 <1%；恰好 1% 不算违约（阈值是「小于」）
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

ERROR_RATE_LIMIT = 0.01


@dataclass(frozen=True, slots=True)
class SLASpec:
    name: str
    ttft_p95_ms: float
    tpot_p95_ms: float


SLA_TIERS: Dict[str, SLASpec] = {
    "interactive": SLASpec("interactive", 800.0, 60.0),
    "standard": SLASpec("standard", 1500.0, 100.0),
    "batch": SLASpec("batch", 5000.0, 200.0),
}


def percentile(values: Sequence[float], p: float) -> float:
    """nearest-rank 百分位。

    选 nearest-rank 而非线性插值：结果总是样本中真实出现过的值，
    评审时可以指着某一条具体请求说「就是这条超了」。
    """
    if not values:
        raise ValueError("percentile 需要至少一个值")
    if not 0 < p <= 100:
        raise ValueError(f"p 必须在 (0, 100]，得到 {p}")
    ordered = sorted(values)
    if p >= 100:
        return ordered[-1]
    rank = math.ceil(p / 100 * len(ordered))
    return ordered[max(rank - 1, 0)]


def _field(result: Any, key: str, default: float = 0.0) -> float:
    """兼容 dict 与 dataclass 两种结果形状（T3 的 RequestResult 是 dataclass）。"""
    if isinstance(result, Mapping):
        return float(result.get(key, default))
    return float(getattr(result, key, default))


def _is_ok(result: Any) -> bool:
    if isinstance(result, Mapping):
        return bool(result.get("ok", True))
    return bool(getattr(result, "ok", True))


@dataclass(slots=True)
class SLAReport:
    sla: SLASpec
    n: int
    n_ok: int
    n_err: int
    ttft_p95_ms: float
    tpot_p95_ms: float
    error_rate: float
    violations: List[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.violations


def evaluate(results: Iterable[Any], sla: SLASpec) -> SLAReport:
    rows = list(results)
    n = len(rows)
    if n == 0:
        return SLAReport(sla, 0, 0, 0, 0.0, 0.0, 0.0, ["empty: 没有请求结果，不能判定通过"])

    ok_rows = [r for r in rows if _is_ok(r)]
    n_ok = len(ok_rows)
    n_err = n - n_ok
    error_rate = n_err / n

    if ok_rows:
        ttft_p95 = percentile([_field(r, "ttft_ms") for r in ok_rows], 95)
        tpot_p95 = percentile([_field(r, "itl_ms") for r in ok_rows], 95)
    else:
        ttft_p95 = tpot_p95 = 0.0

    violations: List[str] = []
    if not ok_rows:
        violations.append("empty: 全部请求失败，延迟无样本")
    else:
        if ttft_p95 > sla.ttft_p95_ms:
            violations.append(f"ttft_p95 {ttft_p95:.1f}ms > {sla.ttft_p95_ms:.0f}ms")
        if tpot_p95 > sla.tpot_p95_ms:
            violations.append(f"tpot_p95 {tpot_p95:.1f}ms > {sla.tpot_p95_ms:.0f}ms")
    if error_rate > ERROR_RATE_LIMIT:
        violations.append(f"error_rate {error_rate:.2%} > {ERROR_RATE_LIMIT:.2%}")

    return SLAReport(
        sla=sla,
        n=n,
        n_ok=n_ok,
        n_err=n_err,
        ttft_p95_ms=ttft_p95,
        tpot_p95_ms=tpot_p95,
        error_rate=error_rate,
        violations=violations,
    )


def find_knee(points: Sequence[Tuple[float, bool]]) -> float:
    """阶梯拐点：返回「最大通过档位」的 qps。

    实测会有抖动（4 qps 掉了、8 qps 又过），所以取 max(passing)，
    而不是「第一次失败的前一档」——后者会低报最大稳定吞吐。
    """
    if not points:
        raise ValueError("find_knee 需要至少一个阶梯点")
    passing = [qps for qps, ok in points if ok]
    return max(passing) if passing else 0.0
