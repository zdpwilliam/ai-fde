"""T6: 网格执行器（决策 C4：max_num_seqs × max_num_batched_tokens 二维网格）。

为什么这个执行器比压测本身更需要测试：
    12 格 × 每格「改配置 → 重启 → 阶梯加压」≈ 5 小时机时。
    一次网络抖动、一次 OOM、一次误按 Ctrl-C，都不能让前面 4 小时的数字白跑。
    所以：结果逐格落盘 + 已完成的格子自动跳过。这两条是硬要求，先测。
"""
import json

import pytest

from bench.matrix import Cell, CellResult, load_done, plan_grid, run_grid
from bench.sla import SLA_TIERS


class TestPlanGrid:
    def test_4x3_gives_twelve_cells(self):
        """C4 决议的标准档网格：seqs 4 档 × batched 3 档。"""
        cells = plan_grid([16, 32, 64, 128], [4096, 8192, 16384])
        assert len(cells) == 12

    def test_keys_are_unique_and_stable(self):
        cells = plan_grid([16, 32], [4096, 8192])
        keys = [c.key for c in cells]
        assert len(set(keys)) == len(keys)
        assert "seqs=16,batched=4096" in keys

    def test_order_is_outer_seqs_inner_batched(self):
        """顺序固定，便于按行读日志、也便于 resume 时对号入座。"""
        cells = plan_grid([16, 32], [4096, 8192])
        assert [c.key for c in cells] == [
            "seqs=16,batched=4096",
            "seqs=16,batched=8192",
            "seqs=32,batched=4096",
            "seqs=32,batched=8192",
        ]

    def test_dedupes_input(self):
        cells = plan_grid([32, 32], [8192, 8192])
        assert len(cells) == 1

    def test_rejects_empty_or_nonpositive(self):
        with pytest.raises(ValueError, match="seqs"):
            plan_grid([], [4096])
        with pytest.raises(ValueError, match="seqs"):
            plan_grid([0], [4096])
        with pytest.raises(ValueError, match="batched"):
            plan_grid([16], [-1])


class TestCellResult:
    def test_as_row_is_json_serialisable(self):
        r = CellResult(
            cell=Cell(32, 8192),
            achieved_qps=12.5,
            ttft_p95_ms=900.0,
            tpot_p95_ms=55.0,
            error_rate=0.0,
            passed=True,
            error=None,
        )
        row = r.as_row()
        assert row["cell"] == "seqs=32,batched=8192"
        json.dumps(row)  # 不抛即通过

    def test_failed_cell_carries_error(self):
        r = CellResult(cell=Cell(32, 8192), achieved_qps=0.0, ttft_p95_ms=None,
                       tpot_p95_ms=None, error_rate=1.0, passed=False, error="boom")
        assert r.as_row()["error"] == "boom"


def make_send(record: dict, fail_on: set[str] | None = None):
    """假 send：按当前格 key 决定是否报错。"""
    fail_on = fail_on or set()

    async def send(spec):
        if record.get("cell") in fail_on:
            raise RuntimeError(f"send failed in {record['cell']}")
        return {
            "ttft_ms": 600.0,
            "itl_ms": 50.0,
            "tokens_out": 10,
            "status": 200,
            "ok": True,
        }

    return send


class TestRunGrid:
    @pytest.mark.asyncio
    async def test_runs_every_cell_and_flushes_each_result(self, tmp_path):
        out = tmp_path / "grid.jsonl"
        cells = plan_grid([16, 32], [4096])
        seen: list[str] = []

        async def reconfig(cell):
            seen.append(cell.key)

        async def ready(cell):
            return None

        async def send(spec):
            return {"ttft_ms": 500.0, "itl_ms": 40.0, "tokens_out": 8, "status": 200, "ok": True}

        results = await run_grid(
            cells,
            reconfigure=reconfig,
            wait_ready=ready,
            send=send,
            specs=[object()],
            sla=SLA_TIERS["standard"],
            qps=4.0,
            duration_s=0.15,
            concurrency=4,
            out_path=str(out),
        )

        assert len(results) == 2
        assert seen == ["seqs=16,batched=4096", "seqs=32,batched=4096"]
        lines = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines() if x.strip()]
        assert len(lines) == 2, "每格跑完必须立刻落盘，崩了也不丢"
        assert all("cell" in row for row in lines)

    @pytest.mark.asyncio
    async def test_resume_skips_completed_cells(self, tmp_path):
        out = tmp_path / "grid.jsonl"
        out.write_text(
            json.dumps({"cell": "seqs=16,batched=4096", "passed": True}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        cells = plan_grid([16, 32], [4096])
        ran: list[str] = []

        async def reconfig(cell):
            ran.append(cell.key)

        async def ready(cell):
            return None

        async def send(spec):
            return {"ttft_ms": 500.0, "itl_ms": 40.0, "tokens_out": 8, "status": 200, "ok": True}

        results = await run_grid(
            cells, reconfigure=reconfig, wait_ready=ready, send=send,
            specs=[object()], sla=SLA_TIERS["standard"],
            qps=4.0, duration_s=0.1, concurrency=4, out_path=str(out),
        )

        assert ran == ["seqs=32,batched=4096"], "已完成的格子不能再跑一遍烧机时"
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_reconfigure_failure_marks_cell_error_and_continues(self, tmp_path):
        """重启失败不能让整整 5 小时的实验停在第 3 格。"""
        out = tmp_path / "grid.jsonl"
        cells = plan_grid([16, 32], [4096])

        async def reconfig(cell):
            if cell.max_num_seqs == 16:
                raise RuntimeError("container restart failed")

        async def ready(cell):
            return None

        async def send(spec):
            return {"ttft_ms": 500.0, "itl_ms": 40.0, "tokens_out": 8, "status": 200, "ok": True}

        results = await run_grid(
            cells, reconfigure=reconfig, wait_ready=ready, send=send,
            specs=[object()], sla=SLA_TIERS["standard"],
            qps=4.0, duration_s=0.1, concurrency=4, out_path=str(out),
        )

        assert len(results) == 2
        assert results[0].passed is False
        assert "restart failed" in results[0].error
        assert results[1].passed is True, "第 1 格失败不影响第 2 格"

    @pytest.mark.asyncio
    async def test_all_requests_failing_marks_cell_failed(self, tmp_path):
        out = tmp_path / "grid.jsonl"
        cells = plan_grid([16], [4096])

        async def reconfig(cell):
            return None

        async def ready(cell):
            return None

        async def send(spec):
            raise RuntimeError("connection refused")

        results = await run_grid(
            cells, reconfigure=reconfig, wait_ready=ready, send=send,
            specs=[object()], sla=SLA_TIERS["standard"],
            qps=4.0, duration_s=0.1, concurrency=2, out_path=str(out),
        )

        assert results[0].passed is False
        assert results[0].error_rate == 1.0


class TestLoadDone:
    def test_reads_keys_from_jsonl(self, tmp_path):
        p = tmp_path / "g.jsonl"
        p.write_text(
            '{"cell": "a"}\n{"cell": "b"}\n\n'.replace('"a"', '"seqs=16,batched=4096"').replace('"b"', '"seqs=32,batched=8192"'),
            encoding="utf-8",
        )
        assert load_done(str(p)) == {"seqs=16,batched=4096", "seqs=32,batched=8192"}

    def test_missing_file_is_empty_set(self, tmp_path):
        assert load_done(str(tmp_path / "nope.jsonl")) == set()

    def test_tolerates_truncated_last_line(self, tmp_path):
        """进程被杀时最后一行可能只写了一半 —— 跳过它，不能让整轮 resume 崩掉。"""
        p = tmp_path / "g.jsonl"
        p.write_text('{"cell": "seqs=16,batched=4096"}\n{"cell": "seqs=32', encoding="utf-8")
        assert load_done(str(p)) == {"seqs=16,batched=4096"}
