"""计费结算：把「用了多少 token」换算成「值多少钱」，并把当时的单价钉进台账。

三个必须成立的性质（对应决策 E17）：

1. **金额只由两个数决定**：输入 token、输出 token；单价来自装配期的环境变量。
   同一份台账用同一个价目复算，必须得到同一笔钱。
2. **单价随行落库**：价目改了之后，旧账仍然按当时的价算得出来。只存金额不存单价，
   等于把「为什么是这么多钱」永久丢掉。
3. **估算是暂估，不是账单**：`tokens_source == "estimate"` 的行照样计费，
   但标注为 `estimated`——它的用途是「先看着」，不能直接开发票。

精度：内部一律用整数微元（1e-6 元）。浮点数在这里是错误的选择——
0.1 + 0.2 的经典问题会让对账差出几分钱，而账单上的几分钱要解释半天。

计价边界（D127）：推理真的发生了才计费。
- 输入被拦（400）、上游失败（502）、审计不可用（503）→ `not_billed`，金额 0；
- 输出被拦（200 + content_filter）→ 上游算过、输出也生成过，照计；
- 用量是估算 → 照计，标 `estimated`。
"""

import logging
import os
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, Mapping, Optional

__all__ = [
    "Charge",
    "PriceBook",
    "NOT_BILLED",
    "STATUS_BILLED",
    "STATUS_ESTIMATED",
    "STATUS_NOT_BILLED",
    "charge",
    "load_price_book",
    "not_billed",
    "yuan",
]

log = logging.getLogger("gateway.billing")

# 一个「百万 token」单位：单价按元/百万 token 报，换算成微元要乘 1e6，
# 再除以 1e6 个 token——两个 1e6 相消，所以金额微元 = 单价微元 × token 数。
TOKENS_PER_UNIT = 1_000_000
MICROS_PER_YUAN_DEFAULT = 1_000_000

STATUS_BILLED = "billed"
STATUS_ESTIMATED = "estimated"
STATUS_NOT_BILLED = "not_billed"

# 台账列默认值用的短名；语义与 STATUS_NOT_BILLED 完全相同
NOT_BILLED = STATUS_NOT_BILLED


@dataclass(frozen=True, slots=True)
class PriceBook:
    """一份价目。单位：微元 / 百万 token。"""

    input_micros_per_million: int = 0
    output_micros_per_million: int = 0
    micros_per_yuan: int = MICROS_PER_YUAN_DEFAULT

    @property
    def is_free(self) -> bool:
        return self.input_micros_per_million == 0 and self.output_micros_per_million == 0

    def price_of(self, prompt_tokens: int, completion_tokens: int) -> int:
        """金额（微元），四舍五入到整数微元。

        中间量用整数算：`(p*pin + c*pout) / 1e6`。先加半个单位再整除，
        避免 Python 的银行家舍入——账单上宁可多一微元，也不要出现「同一笔钱两次算出两个数」。
        """
        p = max(0, int(prompt_tokens))
        c = max(0, int(completion_tokens))
        numerator = (
            p * max(0, int(self.input_micros_per_million))
            + c * max(0, int(self.output_micros_per_million))
        )
        if numerator <= 0:
            return 0
        return (numerator + TOKENS_PER_UNIT // 2) // TOKENS_PER_UNIT


@dataclass(frozen=True, slots=True)
class Charge:
    """一次请求的计费结论，四个字段正好是台账的四列。"""

    cost_micros: int = 0
    price_in_micros: int = 0
    price_out_micros: int = 0
    cost_status: str = STATUS_NOT_BILLED

    def as_columns(self) -> Dict[str, Any]:
        return {
            "cost_micros": self.cost_micros,
            "price_in_micros": self.price_in_micros,
            "price_out_micros": self.price_out_micros,
            "cost_status": self.cost_status,
        }


def not_billed(book: PriceBook) -> Charge:
    """推理没有真的发生（或不该收钱）：金额 0，但仍记录当时单价。

    记单价不是为了钱，是为了让「这条为什么是 0」有据可查——
    否则半年后只能看到一行 0，分不清是免费额度还是失败。
    """
    return Charge(
        cost_micros=0,
        price_in_micros=book.input_micros_per_million,
        price_out_micros=book.output_micros_per_million,
        cost_status=STATUS_NOT_BILLED,
    )


def charge(
    book: PriceBook,
    prompt_tokens: int,
    completion_tokens: int,
    *,
    estimated: bool = False,
    billable: bool = True,
) -> Charge:
    """把用量换算成金额。`billable=False` 表示这次不该计费（上游失败等）。"""
    if not billable:
        return not_billed(book)
    if book.is_free:
        return Charge(
            cost_micros=0,
            price_in_micros=0,
            price_out_micros=0,
            cost_status=STATUS_BILLED,
        )
    return Charge(
        cost_micros=book.price_of(prompt_tokens, completion_tokens),
        price_in_micros=book.input_micros_per_million,
        price_out_micros=book.output_micros_per_million,
        cost_status=STATUS_ESTIMATED if estimated else STATUS_BILLED,
    )


def _env_price(name: str, default: int = 0) -> int:
    """读一个非负整数价目；非法值告警后按 0 处理。

    为什么不抛错：价目配错不该让网关起不来——那会把「账单不准」升级成「服务不可用」。
    但必须告警，否则「怎么一分钱都没收」要查很久。
    """
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        log.warning("%s=%r 不是整数，按 0 计（这条会在台账里标记为免费）", name, raw)
        return 0
    if value < 0:
        log.warning("%s=%r 是负数，按 0 计", name, raw)
        return 0
    return value


def load_price_book(env: Optional[Mapping[str, str]] = None) -> PriceBook:
    """装配期读一次价目（D128：同一进程内不随请求变化）。

    传 `env` 只是为了测试；运行期一律读 `os.environ`。
    """
    if env is not None:
        def read(name: str, default: int = 0) -> int:
            raw = env.get(name)
            if raw is None or str(raw).strip() == "":
                return default
            try:
                value = int(str(raw).strip())
            except ValueError:
                log.warning("%s=%r 不是整数，按 0 计", name, raw)
                return 0
            return value if value >= 0 else 0

        price_in = read("BILLING_PRICE_IN_MICROS_PER_MTOK")
        price_out = read("BILLING_PRICE_OUT_MICROS_PER_MTOK")
        per_yuan = read("BILLING_MICROS_PER_YUAN", MICROS_PER_YUAN_DEFAULT)
        return PriceBook(
            input_micros_per_million=price_in,
            output_micros_per_million=price_out,
            micros_per_yuan=per_yuan if per_yuan > 0 else MICROS_PER_YUAN_DEFAULT,
        )

    per_yuan = _env_price("BILLING_MICROS_PER_YUAN", MICROS_PER_YUAN_DEFAULT)
    return PriceBook(
        input_micros_per_million=_env_price("BILLING_PRICE_IN_MICROS_PER_MTOK"),
        output_micros_per_million=_env_price("BILLING_PRICE_OUT_MICROS_PER_MTOK"),
        micros_per_yuan=per_yuan if per_yuan > 0 else MICROS_PER_YUAN_DEFAULT,
    )


def yuan(cost_micros: int, micros_per_yuan: int = MICROS_PER_YUAN_DEFAULT) -> str:
    """微元 → 元，固定六位小数。字符串而不是浮点，避免下游再舍入一次。"""
    unit = micros_per_yuan if micros_per_yuan > 0 else MICROS_PER_YUAN_DEFAULT
    amount = Decimal(int(cost_micros)) / Decimal(unit)
    return format(amount.quantize(Decimal("0.000001")), "f")
