"""计费换算的单元测试。

这里只测「数怎么算」：价目、取整、暂估标注、美元换算。
「什么时候不该收钱」（批次边界）在 `tests/test_gateway.py::TestBilling` 里测，
因为那取决于请求走到了哪一步。
"""

from decimal import Decimal

import pytest

from gateway.billing import (
    MICROS_PER_YUAN_DEFAULT,
    STATUS_BILLED,
    STATUS_ESTIMATED,
    STATUS_NOT_BILLED,
    Charge,
    PriceBook,
    charge,
    load_price_book,
    not_billed,
    yuan,
)


BOOK = PriceBook(
    input_micros_per_million=2_000_000,   # 2 元 / 百万输入 token
    output_micros_per_million=8_000_000,  # 8 元 / 百万输出 token
)


class TestPriceOf:
    def test_input_only(self):
        # 100 万输入 token × 2 元 = 2 元 = 2_000_000 微元
        assert BOOK.price_of(1_000_000, 0) == 2_000_000

    def test_input_and_output(self):
        # 10 × 2 + 12 × 8 = 20 + 96 = 116 微元
        assert BOOK.price_of(10, 12) == 116

    def test_rounds_half_up_not_bankers(self):
        # 0.5 微元：银行家舍入会给 0，账单口径必须给 1
        book = PriceBook(input_micros_per_million=1, output_micros_per_million=0)
        assert book.price_of(500_000, 0) == 1
        assert book.price_of(499_999, 0) == 0

    def test_negative_tokens_are_clamped(self):
        assert BOOK.price_of(-10, -10) == 0

    def test_free_book(self):
        free = PriceBook()
        assert free.is_free
        assert free.price_of(1_000_000, 1_000_000) == 0


class TestCharge:
    def test_normal_is_billed(self):
        c = charge(BOOK, 10, 12)
        assert c.cost_micros == 116
        assert c.cost_status == STATUS_BILLED
        # 单价随行落库：改价之后旧账仍可复算
        assert c.price_in_micros == 2_000_000
        assert c.price_out_micros == 8_000_000

    def test_estimated_still_charges_but_says_so(self):
        c = charge(BOOK, 10, 12, estimated=True)
        assert c.cost_micros == 116
        assert c.cost_status == STATUS_ESTIMATED

    def test_not_billable_is_zero_and_keeps_prices(self):
        c = charge(BOOK, 10, 12, billable=False)
        assert c.cost_micros == 0
        assert c.cost_status == STATUS_NOT_BILLED
        assert c.price_in_micros == 2_000_000

    def test_free_book_charges_zero_but_billed(self):
        c = charge(PriceBook(), 10, 12)
        assert c.cost_micros == 0
        assert c.cost_status == STATUS_BILLED

    def test_as_columns_is_exactly_the_four_ledger_columns(self):
        assert set(Charge().as_columns()) == {
            "cost_micros",
            "price_in_micros",
            "price_out_micros",
            "cost_status",
        }


class TestPriceBookLoading:
    def test_reads_env(self):
        book = load_price_book(
            {
                "BILLING_PRICE_IN_MICROS_PER_MTOK": "1500000",
                "BILLING_PRICE_OUT_MICROS_PER_MTOK": "6000000",
                "BILLING_MICROS_PER_YUAN": "1000000",
            }
        )
        assert book.input_micros_per_million == 1_500_000
        assert book.output_micros_per_million == 6_000_000

    def test_missing_env_means_free(self):
        book = load_price_book({})
        assert book.is_free

    def test_bad_values_fall_back_to_zero_instead_of_crashing(self):
        """价目配错是「账单不准」，不该升级成「服务起不来」。"""
        book = load_price_book(
            {
                "BILLING_PRICE_IN_MICROS_PER_MTOK": "abc",
                "BILLING_PRICE_OUT_MICROS_PER_MTOK": "-5",
            }
        )
        assert book.input_micros_per_million == 0
        assert book.output_micros_per_million == 0

    def test_zero_micros_per_yuan_falls_back(self):
        book = load_price_book({"BILLING_MICROS_PER_YUAN": "0"})
        assert book.micros_per_yuan == MICROS_PER_YUAN_DEFAULT


class TestYuan:
    def test_six_decimals(self):
        assert yuan(116) == "0.000116"
        assert yuan(0) == "0.000000"
        assert yuan(1_000_000) == "1.000000"

    def test_custom_unit(self):
        # 某些云按「1 元 = 10^4 微元」的内部口径记账
        assert yuan(15_000, micros_per_yuan=10_000) == "1.500000"

    def test_matches_decimal_exactly(self):
        """字符串结果必须与 Decimal 计算逐位一致——下游可能直接拿去开票。"""
        expected = format(
            (Decimal(123_456_789) / Decimal(MICROS_PER_YUAN_DEFAULT)).quantize(
                Decimal("0.000001")
            ),
            "f",
        )
        assert yuan(123_456_789) == expected
