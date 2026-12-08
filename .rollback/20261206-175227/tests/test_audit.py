from gateway.audit.chain import GENESIS, compute_row_hash
from gateway.audit.store import AuditLog, InMemoryAuditBackend


async def _log(**kw):
    log = AuditLog(kw.pop("_backend", InMemoryAuditBackend()), full_text=kw.pop("_full", False))
    row = await log.append(
        actor=kw.pop("actor", "u"),
        role=kw.pop("role", "tenant-user"),
        action=kw.pop("action", "chat"),
        model=kw.pop("model", "m"),
        prompt=kw.pop("prompt", "hi"),
        output=kw.pop("output", "ok"),
    )
    return log, row


class TestChainLinks:
    async def test_first_row_points_at_genesis(self):
        _, row = await _log()
        assert row["prev_hash"] == GENESIS

    async def test_each_row_points_at_previous(self):
        backend = InMemoryAuditBackend()
        log = AuditLog(backend)
        a = await log.append(actor="u", role="tenant-user", action="chat", model="m", prompt="1")
        b = await log.append(actor="u", role="tenant-user", action="chat", model="m", prompt="2")
        assert b["prev_hash"] == a["row_hash"]
        assert a["row_hash"] != b["row_hash"]

    async def test_clean_chain_verifies(self):
        backend = InMemoryAuditBackend()
        log = AuditLog(backend)
        for i in range(5):
            await log.append(actor="u", role="tenant-user", action="chat", model="m", prompt=str(i))
        report = await log.verify_chain()
        assert report.ok and report.checked == 5

    async def test_empty_log_verifies(self):
        report = await AuditLog(InMemoryAuditBackend()).verify_chain()
        assert report.ok and report.checked == 0


class TestTamperDetection:
    async def test_content_edit_reports_that_row(self):
        backend = InMemoryAuditBackend()
        log = AuditLog(backend)
        for i in range(4):
            await log.append(actor="u", role="tenant-user", action="chat", model="m", prompt=f"p{i}")
        backend.tamper(1, prompt_excerpt="HACKED")
        report = await log.verify_chain()
        assert not report.ok
        assert report.first_bad_index == 1
        assert report.first_bad_id == 2
        assert "内容被改写" in report.reason

    async def test_deleted_row_shifts_break_to_next_row(self):
        backend = InMemoryAuditBackend()
        log = AuditLog(backend)
        for i in range(4):
            await log.append(actor="u", role="tenant-user", action="chat", model="m", prompt=f"p{i}")
        backend.delete(1)  # 删掉第 2 行
        report = await log.verify_chain()
        assert not report.ok
        # 删的是 index 1，但断点出现在原 index 2 现在的位置
        assert report.first_bad_index == 1
        assert "被删除" in report.reason

    async def test_appended_forged_row_detected(self):
        backend = InMemoryAuditBackend()
        log = AuditLog(backend)
        await log.append(actor="u", role="tenant-user", action="chat", model="m", prompt="real")
        # 直接往存储里塞一行，没走 append（没算正确的 row_hash）
        backend._rows.append(
            {
                "id": 99,
                "ts": "2026-01-01T00:00:00+00:00",
                "actor": "ghost",
                "role": "admin",
                "action": "chat",
                "model": "m",
                "prompt_tokens": 0,
                "prompt_sha256": "",
                "prompt_excerpt": "",
                "output_sha256": "",
                "filter_verdict": "",
                "status": 200,
                "client_ip": "",
                "prev_hash": backend._rows[-1]["row_hash"],
                "row_hash": "f" * 64,
            }
        )
        report = await log.verify_chain()
        assert not report.ok and report.first_bad_index == 1

    async def test_first_bad_is_the_earliest_not_the_latest(self):
        """链一旦断了，后面每行都对不上；报告必须给最早的那个，否则运维会修错地方。"""
        backend = InMemoryAuditBackend()
        log = AuditLog(backend)
        for i in range(5):
            await log.append(actor="u", role="tenant-user", action="chat", model="m", prompt=f"p{i}")
        backend.tamper(1, status=500)
        backend.tamper(3, status=500)
        report = await log.verify_chain()
        assert report.first_bad_index == 1


class TestContentMinimisation:
    async def test_zero_excerpt_stores_no_text_at_all(self):
        """excerpt_len=0 是 PII 场景该用的档位：库里只有哈希，反查不了原文。"""
        log = AuditLog(InMemoryAuditBackend(), excerpt_len=0)
        row = await log.append(
            actor="u", role="tenant-user", action="chat", model="m",
            prompt="张三的身份证号是 110101199001011234",
        )
        assert "110101199001011234" not in str(row)
        assert row["prompt_excerpt"] == ""
        assert "prompt_text" not in row
        assert len(row["prompt_sha256"]) == 64

    async def test_default_excerpt_does_carry_head_of_prompt(self):
        """把已知残留风险固化成断言，而不是假装不存在。

        默认 128 字摘要会把 prompt 开头带进库；含 PII 的租户必须设 excerpt_len=0。
        实验报告的成本/合规章节要写明这个取舍，否则「数据不出域」是空话。
        """
        _, row = await _log(prompt="张三的身份证号是 110101199001011234")
        assert "110101199001011234" in row["prompt_excerpt"]
        assert "prompt_text" not in row
        assert len(row["prompt_sha256"]) == 64

    async def test_excerpt_truncated_to_128(self):
        _, row = await _log(prompt="字" * 500)
        assert len(row["prompt_excerpt"]) == 128

    async def test_excerpt_flattens_newlines(self):
        _, row = await _log(prompt="第一行\n第二行\t制表")
        assert "\n" not in row["prompt_excerpt"]
        assert row["prompt_excerpt"] == "第一行 第二行 制表"

    async def test_full_text_mode_keeps_body(self):
        backend = InMemoryAuditBackend()
        log = AuditLog(backend, full_text=True)
        row = await log.append(actor="u", role="tenant-user", action="chat", model="m", prompt="原文")
        assert row["prompt_text"] == "原文"


class TestConcurrency:
    async def test_parallel_appends_do_not_fork_chain(self):
        import asyncio

        backend = InMemoryAuditBackend()
        log = AuditLog(backend)
        await asyncio.gather(
            *[
                log.append(actor=f"u{i}", role="tenant-user", action="chat", model="m", prompt=str(i))
                for i in range(10)
            ]
        )
        report = await log.verify_chain()
        assert report.ok and report.checked == 10

class TestTokenColumns:
    """输出用量与用量来源（决策 E13）：两个数都必须进台账，且篡改得看得出来。"""

    async def test_row_carries_output_tokens_and_source(self):
        log = AuditLog(InMemoryAuditBackend())
        row = await log.append(
            actor="u",
            role="tenant-user",
            action="chat",
            model="m",
            prompt="hi",
            tokens_in=7,
            tokens_out=3,
            tokens_source="upstream",
        )
        assert row["prompt_tokens"] == 7
        assert row["tokens_out"] == 3
        assert row["tokens_source"] == "upstream"

    async def test_default_source_is_estimate(self):
        log = AuditLog(InMemoryAuditBackend())
        row = await log.append(
            actor="u", role="tenant-user", action="chat", model="m", prompt="hi",
            tokens_in=5,
        )
        assert row["tokens_out"] == 0
        assert row["tokens_source"] == "estimate"

    async def test_tokens_source_is_tamper_evident(self):
        backend = InMemoryAuditBackend()
        log = AuditLog(backend)
        await log.append(
            actor="u", role="tenant-user", action="chat", model="m", prompt="hi",
            tokens_in=5, tokens_out=2, tokens_source="estimate",
        )
        backend.tamper(0, tokens_source="upstream")  # 把估算改标成真值
        report = await log.verify_chain()
        assert not report.ok
        assert report.first_bad_index == 0

    async def test_legacy_row_without_token_columns_still_verifies(self):
        """升级前写入的行不含这两个键；哈希按每行自己的键算，因此旧行不受影响。"""
        backend = InMemoryAuditBackend()
        legacy = {
            "ts": 1.0,
            "actor": "u",
            "role": "tenant-user",
            "action": "chat",
            "model": "m",
            "prompt_tokens": 5,
            "prompt_sha256": "x",
            "prompt_excerpt": "hi",
            "output_sha256": "y",
            "filter_verdict": "clean",
            "status": 200,
            "client_ip": "",
            "request_id": "",
            "prev_hash": GENESIS,
        }
        legacy["row_hash"] = compute_row_hash(GENESIS, legacy)
        await backend.insert(legacy)
        log = AuditLog(backend)
        await log.append(
            actor="u", role="tenant-user", action="chat", model="m", prompt="new",
            tokens_in=6, tokens_out=4, tokens_source="upstream",
        )
        report = await log.verify_chain()
        assert report.ok and report.checked == 2
