"""T3-b: 单请求结果模型与延迟口径。

口径必须与 SLA 判定（bench/sla.py）一致，否则 p95 会一个算 0 一个算真实值。
"""
import pytest

from bench.client.models import RequestResult


class TestOk:
    def test_ok_when_no_error_and_2xx(self):
        assert RequestResult(ttft_ms=12.0, itl_ms=8.0, tokens_out=5, status=200).ok

    def test_not_ok_on_error_message(self):
        r = RequestResult(ttft_ms=0.0, itl_ms=0.0, tokens_out=0, status=200, error="conn reset")
        assert not r.ok

    def test_not_ok_on_http_error_status(self):
        assert not RequestResult(ttft_ms=0.0, itl_ms=0.0, tokens_out=0, status=503).ok

    def test_not_ok_when_zero_tokens(self):
        """200 但一个 token 都没吐（例如被内容过滤拦掉），算失败，否则吞吐会被高估。"""
        assert not RequestResult(ttft_ms=10.0, itl_ms=0.0, tokens_out=0, status=200).ok


class TestDerived:
    def test_elapsed_ms_reconstructed_from_ttft_itl_tokens(self):
        r = RequestResult(ttft_ms=100.0, itl_ms=10.0, tokens_out=11, status=200)
        assert r.elapsed_ms == pytest.approx(200.0)

    def test_single_token_elapsed_equals_ttft(self):
        r = RequestResult(ttft_ms=100.0, itl_ms=0.0, tokens_out=1, status=200)
        assert r.elapsed_ms == pytest.approx(100.0)

    def test_zero_tokens_elapsed_is_ttft_only(self):
        r = RequestResult(ttft_ms=42.0, itl_ms=0.0, tokens_out=0, status=200)
        assert r.elapsed_ms == pytest.approx(42.0)

    def test_as_dict_for_sla_evaluate(self):
        """sla.evaluate 既吃 dict 也吃 dataclass；这里锁定 dict 投影的键名。"""
        r = RequestResult(ttft_ms=1.0, itl_ms=2.0, tokens_out=3, status=200)
        d = r.as_dict()
        assert d["ttft_ms"] == 1.0 and d["itl_ms"] == 2.0 and d["ok"] is True

    def test_tokens_out_must_be_non_negative(self):
        with pytest.raises(ValueError):
            RequestResult(ttft_ms=0.0, itl_ms=0.0, tokens_out=-1, status=200)
