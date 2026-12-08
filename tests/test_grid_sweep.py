"""T6: 网格执行器的阶梯版（每格跑多档 qps 找拐点）。

与 tests/test_matrix.py 的分工：
    那边测「单档网格」—— 一架一档，只问「这一格达不达标」；
    这边测「阶梯网格」—— 每格内部还要找拐点，且每格落一份 jsonl。

守的三条线：
    1. 崩在第 7 格第 4 档时，前 6 格与第 7 格前 3 档的数字必须都还在盘上；
    2. resume 只跳「有 final 标记」的格子 —— 半截格子必须整个重跑，
       否则 append 会把两轮的数字混进同一份文件，拐点就再也算不清了；
    3. 单格重启失败不得中断整轮，但必须留下 error 与 passed=False。
"""

import json
from pathlib import Path
from typing import Any, List

import pytest

from bench.client.models import RequestResult
from bench.matrix import Cell, run_grid_sweep
from bench.sla import SLA_TIERS

TIERS = [4.0, 8.0, 16.0]
CELLS = [Cell(8, 1024), Cell(16, 2048)]


def make_send(*, fail_from: int = 0, tokens: int = 21, itl_ms: float = 30.0):
    """第 fail_from 个请求起返回 500；计数跨档累计，因此三档的成败可精确编排。"""
    calls = {"n": 0}

    async def send(spec: Any) -> RequestResult:
        calls["n"] += 1
        if fail_from and calls["n"] >= fail_from:
            return RequestResult(
                ttft_ms=0.0, itl_ms=0.0, tokens_out=0, status=500, error="engine overloaded"
            )
        return RequestResult(
            ttft_ms=120.0, itl_ms=itl_ms, tokens_out=tokens, status=200
        )

    return send


def read_rows(path: Path) -> List[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def cell_path(out_dir: Path, cell: Cell) -> Path:
    return out_dir / f"E1-1__seqs{cell.max_num_seqs}__btok{cell.max_num_batched_tokens}.jsonl"


class Recorder:
    def __init__(self) -> None:
        self.reconfigured: List[str] = []
        self.waited: List[str] = []

    async def reconfigure(self, cell: Cell) -> None:
        self.reconfigured.append(cell.key)

    async def wait_ready(self, cell: Cell) -> None:
        self.waited.append(cell.key)


async def run(out_dir: Path, cells=CELLS, *, send=None, rec=None, probe=None, resume=True):
    rec = rec or Recorder()
    return await run_grid_sweep(
        list(cells),
        reconfigure=rec.reconfigure,
        wait_ready=rec.wait_ready,
        send=send or make_send(),
        specs=[object()],
        sla=SLA_TIERS["standard"],
        tiers=TIERS,
        duration_s=0.5,
        concurrency=4,
        out_dir=out_dir,
        exp="E1-1",
        profile="fixed",
        probe=probe,
        resume=resume,
    )


class TestPerCellFiles:
    async def test_writes_one_file_per_cell(self, tmp_path):
        summaries = await run(tmp_path)
        assert len(summaries) == 2
        for cell in CELLS:
            assert cell_path(tmp_path, cell).exists(), cell.key

    async def test_tier_rows_then_final_marker(self, tmp_path):
        await run(tmp_path)
        rows = read_rows(cell_path(tmp_path, CELLS[0]))
        finals = [r for r in rows if r.get("final") is True]
        assert len(finals) == 1, "每格只能有一行 final"
        tiers = [r for r in rows if r.get("final") is not True and r.get("kind") != "probe"]
        assert len(tiers) == len(TIERS)
        assert [r["qps"] for r in tiers] == TIERS

    async def test_final_row_is_the_last_line(self, tmp_path):
        """final 写在最后，崩溃时读到的就是「没跑完」而不是「跑完了」。"""
        await run(tmp_path)
        rows = read_rows(cell_path(tmp_path, CELLS[1]))
        assert rows[-1]["final"] is True

    async def test_tier_rows_carry_the_grid_coordinates(self, tmp_path):
        await run(tmp_path)
        for row in read_rows(cell_path(tmp_path, CELLS[0])):
            assert row["seqs"] == CELLS[0].max_num_seqs
            assert row["btok"] == CELLS[0].max_num_batched_tokens
            assert row["exp"] == "E1-1"
            assert row["sla"] == "standard"

    async def test_tier_rows_carry_token_throughput(self, tmp_path):
        """token 吞吐是 C5 成本模型的分母，不能只留 req/s。"""
        await run(tmp_path)
        tiers = [r for r in read_rows(cell_path(tmp_path, CELLS[0])) if r.get("final") is not True]
        assert all(r["tokens_out"] > 0 for r in tiers if r["completed"] > 0)
        assert all(r["throughput_tok_s"] > 0 for r in tiers if r["completed"] > 0)


class TestKnee:
    async def test_knee_is_last_passing_tier(self, tmp_path):
        # 前 2 个请求通过（tier qps=4 只发 2 条），从第 3 个起全部 500。
        summaries = await run(tmp_path, send=make_send(fail_from=3))
        s = summaries[0]
        assert s.knee_qps == TIERS[0]
        assert s.passed is True
        assert s.best is not None and s.best.qps == TIERS[0]

    async def test_all_failing_cell_reports_zero_knee(self, tmp_path):
        summaries = await run(tmp_path, send=make_send(fail_from=1))
        s = summaries[0]
        assert s.knee_qps == 0.0
        assert s.passed is False

    async def test_final_row_records_knee_numbers(self, tmp_path):
        await run(tmp_path, send=make_send(fail_from=3))
        final = read_rows(cell_path(tmp_path, CELLS[0]))[-1]
        assert final["qps"] == TIERS[0]
        assert final["passed"] is True
        assert final["throughput_req_s"] is not None
        assert final["ttft_p95"] is not None
        assert final["error_rate"] == 0.0

    async def test_early_stop_after_two_consecutive_violations(self, tmp_path):
        await run(tmp_path, send=make_send(fail_from=1))
        rows = [r for r in read_rows(cell_path(tmp_path, CELLS[0])) if r.get("final") is not True]
        assert len(rows) < len(TIERS), "全败时不该把三档白跑完"
        assert rows[-1].get("final") is not True


class TestResume:
    async def test_skips_cells_that_have_a_final_marker(self, tmp_path):
        rec = Recorder()
        await run(tmp_path, cells=[CELLS[0]], rec=rec)
        rec.reconfigured.clear()
        rec.waited.clear()

        summaries = await run(tmp_path, rec=rec)
        assert rec.reconfigured == [CELLS[1].key], "已收口的格子不该再重启一轮容器"
        assert len(summaries) == 2

    async def test_half_finished_cell_is_rerun_not_appended(self, tmp_path):
        path = cell_path(tmp_path, CELLS[0])
        path.write_text(
            json.dumps({"cell": CELLS[0].key, "seqs": 8, "btok": 1024, "qps": 4.0, "completed": 2}),
            encoding="utf-8",
        )
        await run(tmp_path, cells=[CELLS[0]])
        rows = [r for r in read_rows(path) if r.get("final") is not True]
        assert len(rows) == len(TIERS), "半截格子要整个重跑，不能 append 出两套档位"

    async def test_resume_disabled_reruns_everything(self, tmp_path):
        await run(tmp_path, cells=[CELLS[0]])
        rows = [r for r in read_rows(cell_path(tmp_path, CELLS[0])) if r.get("final") is not True]
        await run(tmp_path, cells=[CELLS[0]], resume=False)
        again = [r for r in read_rows(cell_path(tmp_path, CELLS[0])) if r.get("final") is not True]
        assert len(again) == len(TIERS), "resume=False 时文件要重写，不是追加"


class TestFailureIsolation:
    async def test_reconfigure_failure_marks_cell_but_continues(self, tmp_path):
        class Boom(Recorder):
            async def reconfigure(self, cell: Cell) -> None:
                await super().reconfigure(cell)
                if cell.key == CELLS[0].key:
                    raise RuntimeError("docker compose up failed: no such profile")

        summaries = await run(tmp_path, rec=Boom())
        assert summaries[0].passed is False
        assert "docker compose up failed" in (summaries[0].error or "")
        assert summaries[1].passed is True, "一格重启失败不得中断整轮"
        final = read_rows(cell_path(tmp_path, CELLS[0]))[-1]
        assert final["final"] is True
        assert final["passed"] is False
        assert "docker compose up failed" in final["error"]

    async def test_health_timeout_marks_cell_but_continues(self, tmp_path):
        class Slow(Recorder):
            async def wait_ready(self, cell: Cell) -> None:
                await super().wait_ready(cell)
                if cell.key == CELLS[1].key:
                    raise TimeoutError("/health 未在 600s 内就绪")

        summaries = await run(tmp_path, rec=Slow())
        assert summaries[1].passed is False
        assert "600s" in (summaries[1].error or "")
        assert summaries[0].passed is True

    async def test_failed_cell_keeps_empty_numbers_not_zeros(self, tmp_path):
        """0.0 会被 T7 画成「延迟为零」，空值才是「没测到」。"""
        class Boom(Recorder):
            async def reconfigure(self, cell: Cell) -> None:
                raise RuntimeError("boom")

        await run(tmp_path, rec=Boom())
        final = read_rows(cell_path(tmp_path, CELLS[0]))[-1]
        assert final["throughput_req_s"] is None
        assert final["ttft_p95"] is None
        assert final["tpot_p95"] is None
        assert final["qps"] == 0.0


class TestProbe:
    async def test_probe_row_lands_before_the_cell(self, tmp_path):
        seen: List[str] = []

        def probe(cell: Cell) -> dict:
            seen.append(cell.key)
            return {"kind": "probe", "free_g": {"used_gb": 12}, "gpu_used_mb": 78000}

        await run(tmp_path, probe=probe)
        assert seen == [c.key for c in CELLS]
        rows = read_rows(cell_path(tmp_path, CELLS[0]))
        assert rows[0]["kind"] == "probe"
        assert rows[0]["gpu_used_mb"] == 78000

    async def test_probe_failure_does_not_abort_the_cell(self, tmp_path):
        def probe(cell: Cell) -> dict:
            raise RuntimeError("nvidia-smi not found")

        summaries = await run(tmp_path, probe=probe)
        assert all(s.passed for s in summaries)
        first = read_rows(cell_path(tmp_path, CELLS[0]))[0]
        assert first["kind"] == "probe"
        assert "nvidia-smi" in first["error"]


class TestValidation:
    async def test_empty_cells_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="cells"):
            await run(tmp_path, cells=[])

    async def test_empty_tiers_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="tiers"):
            await run_grid_sweep(
                CELLS,
                reconfigure=Recorder().reconfigure,
                wait_ready=Recorder().wait_ready,
                send=make_send(),
                specs=[object()],
                sla=SLA_TIERS["standard"],
                tiers=[],
                duration_s=0.5,
                concurrency=4,
                out_dir=tmp_path,
                exp="E1-1",
            )
