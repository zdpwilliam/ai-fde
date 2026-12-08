"""成本模型（决策 D1 / D2.1 / D3 / D4）。

三个口径为什么必须同时给：
    同一台机器、同一份压测数据，只因「分母算哪些 token」不同，单价能差 4 倍。
    - output_only：分母只算 output token —— 卖给按输出计费的 API 客户时用
    - in_out：分母算 prompt+output —— 自建机房看「我处理了多少 token」时用
    - weighted：以 output 为记账单位、input 按 input_weight 折算 —— 主流厂商的计费方式
    只报一个数，读者无法判断你是「便宜」还是「口径选得巧」。所以 D1 决议三者并排。

MFU 为什么用 2×P×tok_s / peak：
    Transformer 每 token 前向约 2×参数量 次浮点运算（一次乘加算 2 FLOPs）。
    decode 阶段受显存带宽限制，MFU 天然很低（单卡 500 tok/s 时约 10%），
    这恰恰是「连续批处理把 MFU 从 5% 拉到 20%」这类结论的量化依据。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict

TOKENS_PER_HOUR = 3600.0
MILLION = 1_000_000.0

# Qwen2.5-32B 非嵌入参数量级（B1 决议的主实验模型）
QWEN_32B_PARAMS = 32.8e9
# A100 80G SXM BF16 峰值（无 sparsity）。A100 是 Ampere，没有 FP8 —— 这正是选 AWQ 的原因。
A100_BF16_PEAK_FLOPS = 312e12


@dataclass(frozen=True, slots=True)
class CostInputs:
    """一次成本核算的全部输入。价格单位统一为「元」，吞吐为「token/秒」。"""

    gpu_price_per_hour: float
    tok_s: float
    ratio_out: float = 0.25
    input_weight: float = 0.25

    def __post_init__(self) -> None:
        if self.gpu_price_per_hour < 0:
            raise ValueError(f"gpu_price_per_hour 不能为负: {self.gpu_price_per_hour}")
        if self.tok_s < 0:
            raise ValueError(f"tok_s 不能为负: {self.tok_s}")
        if not 0.0 < self.ratio_out <= 1.0:
            raise ValueError(f"ratio_out 必须在 (0, 1] 内: {self.ratio_out}")
        if self.input_weight < 0:
            raise ValueError(f"input_weight 不能为负: {self.input_weight}")


def cost_per_million(inputs: CostInputs) -> float:
    """元 / 百万 token（分母 = prompt + output 全部 token，即 in_out 口径）。"""
    if inputs.tok_s <= 0:
        raise ValueError(f"tok_s 必须为正才能算单位成本: {inputs.tok_s}")
    if inputs.gpu_price_per_hour < 0:
        raise ValueError(f"gpu_price_per_hour 不能为负: {inputs.gpu_price_per_hour}")
    tokens_per_hour = inputs.tok_s * TOKENS_PER_HOUR
    return inputs.gpu_price_per_hour * MILLION / tokens_per_hour


def three_ways(inputs: CostInputs) -> Dict[str, float]:
    """D1：三口径并排。返回 {口径: 元/百万 token}。"""
    if not 0.0 < inputs.ratio_out <= 1.0:
        raise ValueError(f"ratio_out 必须在 (0, 1] 内: {inputs.ratio_out}")
    if inputs.input_weight < 0:
        raise ValueError(f"input_weight 不能为负: {inputs.input_weight}")
    price = inputs.gpu_price_per_hour
    per_hour = inputs.tok_s * TOKENS_PER_HOUR
    if per_hour <= 0:
        raise ValueError(f"tok_s 必须为正: {inputs.tok_s}")

    out_h = per_hour * inputs.ratio_out
    in_h = per_hour - out_h
    billed_h = out_h + inputs.input_weight * in_h

    return {
        "output_only": price * MILLION / out_h,
        "in_out": price * MILLION / per_hour,
        "weighted": price * MILLION / billed_h,
    }


def cost_with_utilisation(inputs: CostInputs, utilisation: float) -> float:
    """D3：按利用率折算。只卖出 50% 算力时，同一个 token 的成本翻倍。

    利用率取压测期间的平均值（不是峰值），否则会把「能跑多快」当成「卖了多少钱」。
    """
    if not 0.0 < utilisation <= 1.0:
        raise ValueError(f"utilisation 必须在 (0, 1] 内: {utilisation}")
    return cost_per_million(inputs) / utilisation


def mfu_decode(
    tok_s: float,
    *,
    params: float = QWEN_32B_PARAMS,
    peak_flops: float = A100_BF16_PEAK_FLOPS,
) -> float:
    """D4：decode 阶段 MFU = 2×P×tok_s / peak。

    不做静默裁剪：算出 >1 说明 params 或 peak 填错，调用方应当看见荒谬值而不是被抹平。
    """
    if tok_s < 0:
        raise ValueError(f"tok_s 不能为负: {tok_s}")
    if tok_s == 0:
        return 0.0
    return 2.0 * params * tok_s / peak_flops


def mfu_prefill(
    prompt_tokens: int,
    wall_s: float,
    *,
    params: float = QWEN_32B_PARAMS,
    peak_flops: float = A100_BF16_PEAK_FLOPS,
) -> float:
    """prefill 阶段 MFU = 2×P×T_prompt / (wall_s × peak)。

    下界校验：32B 在 A100 BF16 上算 4096 token 至少要 537 TFLOP / 312 TFLOPS ≈ 1.72s。
    实测远快于此，一定是计时范围没包住（比如只测了最后一个 chunk）。
    """
    if prompt_tokens < 0:
        raise ValueError(f"prompt_tokens 不能为负: {prompt_tokens}")
    if wall_s <= 0:
        raise ValueError(f"wall_s 必须为正: {wall_s}")
    return 2.0 * params * prompt_tokens / (wall_s * peak_flops)


def cost_per_successful_task(
    cost_per_million_token: float,
    tokens_per_task: float,
    *,
    success_rate: float = 1.0,
) -> float:
    """把「元/百万 token」派生成「元/成功任务」（台账 C11）。

    ``元/成功任务 = cpt × 每任务 token 数 / 1e6 / 成功率``

    失败任务也烧算力，所以要除以成功率而不是只算成功那部分；成功率 1.0 时就是纯
    token 换算。**这不是第二套口径**：对外只报元/百万 token，本函数只在内部核算
    （例如「一次合同审阅多少钱」）时用。
    """
    if cost_per_million_token < 0:
        raise ValueError(f"元/百万 token 不能为负：{cost_per_million_token}")
    if tokens_per_task <= 0:
        raise ValueError(f"每任务 token 数必须为正：{tokens_per_task}")
    if not 0 < success_rate <= 1.0:
        raise ValueError(f"成功率必须在 (0, 1]：{success_rate}")
    return cost_per_million_token * tokens_per_task / 1_000_000 / success_rate


def breakeven_tok_s(gpu_price_per_hour: float, api_price_per_million: float) -> float:
    """D2.1：自建 vs 买 API 的盈亏平衡吞吐（token/秒）。

    令 自建单价 = API 单价：
        gpu_price × 1e6 / (tok_s × 3600) = api_price
    解出 tok_s* = gpu_price × 1e6 / (api_price × 3600)

    低于它 → 直接买 API 更省；高于它 → 自建开始划算。
    """
    if api_price_per_million <= 0:
        raise ValueError(f"api_price_per_million 必须为正: {api_price_per_million}")
    if gpu_price_per_hour < 0:
        raise ValueError(f"gpu_price_per_hour 不能为负: {gpu_price_per_hour}")
    return gpu_price_per_hour * MILLION / (api_price_per_million * TOKENS_PER_HOUR)


def breakeven_verdict(
    *,
    measured_tok_s: float,
    gpu_price_per_hour: float,
    api_price_per_million: float,
) -> str:
    """把实测吞吐与平衡点比一下，给一句能直接抄进报告的结论。"""
    be = breakeven_tok_s(gpu_price_per_hour, api_price_per_million)
    if measured_tok_s >= be:
        return (
            f"划算：实测 {measured_tok_s:.0f} tok/s ≥ 平衡点 {be:.0f} tok/s"
            f"（{gpu_price_per_hour:g} 元/卡时 vs API {api_price_per_million:g} 元/百万 token）"
        )
    return (
        f"不划算：实测 {measured_tok_s:.0f} tok/s < 平衡点 {be:.0f} tok/s，"
        f"同等负载直接买 API 更省；只有复用率/数据不出域等非价格因素才支撑自建"
    )
