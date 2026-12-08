"""导出件与独立验链的一致性测试。

这一组的关键不是「能导出」，而是「第三方拿到文件能自己算出同一个结论」：
导出件里少一列、多了待补行、或验链脚本与 chain.py 漂移，都会让这份文件
在交接现场失效——而失效的样子看起来跟「有人篡改」一模一样。
"""

import json
import sys
from pathlib import Path

from gateway.audit.chain import compute_row_hash as chain_hash
from gateway.audit.export import iter_export_lines, export_to_file
from gateway.audit.spool import AuditSpool
from gateway.audit.store import AuditLog, InMemoryAuditBackend

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import audit_verify  # noqa: E402


class DownBackend(InMemoryAuditBackend):
    """主库下线：读也失败（真实故障里连接是断的）。"""

    __slots__ = ("down",)

    def __init__(self):
        super().__init__()
        object.__setattr__(self, "down", False)

    async def last_hash(self):
        if self.down:
            raise RuntimeError("connect to postgres failed")
        return await super().last_hash()

    async def insert(self, row):
        if self.down:
            raise RuntimeError("connect to postgres failed")
        return await super().insert(row)


class FixedRowsBackend:
    """预置固定行，用来看清时间窗的边界语义（append 的秒级 ts 分不开）。"""

    def __init__(self, rows):
        self._fixed = [dict(r) for r in rows]

    async def last_hash(self):
        return self._fixed[-1]["row_hash"] if self._fixed else "0" * 64

    async def insert(self, row):
        self._fixed.append(dict(row))
        return dict(row)

    async def rows(self):
        return [dict(r) for r in self._fixed]


async def _seed(count=3, *, backend=None, spool=None):
    log = AuditLog(backend or InMemoryAuditBackend(), spool=spool, full_text=True)
    for i in range(count):
        await log.append(
            actor="tenant", role="tenant-user", action="chat", model="m",
            prompt=f"问题 {i}", output=f"回答 {i}", tokens_in=10 + i,
            tokens_out=12 + i, filter_verdict="clean", status=200,
        )
    return log


def _write(tmp_path, name, lines):
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestExportRoundTrip:
    async def test_export_then_verify_passes(self, tmp_path):
        log = await _seed(3)
        rows = await log.iter_rows()
        out = tmp_path / "audit.ndjson"
        count = export_to_file(out, rows=rows)
        assert count == 4  # meta + 3 行
        result = audit_verify.verify([str(out)])
        assert result["ok"] is True
        assert result["checked"] == 3

    async def test_meta_matches_first_and_last(self, tmp_path):
        log = await _seed(3)
        lines = list(iter_export_lines(rows=await log.iter_rows()))
        meta = json.loads(lines[0])
        first = json.loads(lines[1])
        last = json.loads(lines[-1])
        assert meta["format_version"] == 1
        assert meta["count"] == 3
        assert meta["first_row_hash"] == first["row_hash"]
        assert meta["last_row_hash"] == last["row_hash"]

    async def test_export_keeps_every_hash_relevant_column(self, tmp_path):
        log = await _seed(1)
        lines = list(iter_export_lines(rows=await log.iter_rows()))
        row = json.loads(lines[1])
        # 哈希输入是整行（除 id/row_hash）：任何一列缺了，对方复算就断在这一行
        for column in ("ts", "actor", "role", "action", "model",
                       "prompt_tokens", "prompt_sha256", "filter_verdict",
                       "status", "prev_hash", "row_hash", "tokens_out", "tokens_source"):
            assert column in row, column
        assert audit_verify.compute_row_hash(row["prev_hash"], row) == row["row_hash"]


class TestTamperDetection:
    async def test_changed_content_is_located(self, tmp_path):
        log = await _seed(3)
        lines = list(iter_export_lines(rows=await log.iter_rows()))
        victim = json.loads(lines[2])
        victim["status"] = 500
        lines[2] = json.dumps(victim, ensure_ascii=False, separators=(",", ":"))
        out = _write(tmp_path, "tampered.ndjson", lines)

        result = audit_verify.verify([str(out)])
        assert result["ok"] is False
        assert result["row"] == 2  # 文件第 2 行（meta 之后第一行）
        assert "row_hash" in result["reason"]

    async def test_deleted_middle_row_breaks_link(self, tmp_path):
        log = await _seed(3)
        lines = list(iter_export_lines(rows=await log.iter_rows()))
        del lines[2]  # 删掉中间那行
        meta = json.loads(lines[0])
        meta["count"] = 2
        meta["last_row_hash"] = json.loads(lines[-1])["row_hash"]
        lines[0] = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
        out = _write(tmp_path, "deleted.ndjson", lines)

        result = audit_verify.verify([str(out)])
        assert result["ok"] is False
        assert "prev_hash" in result["reason"]


class TestPendingRows:
    async def test_pending_rows_are_not_exported(self, tmp_path):
        down = DownBackend()
        log = AuditLog(down, spool=AuditSpool(tmp_path / "spool"), full_text=True)
        await log.append(actor="t", role="tenant-user", action="chat", model="m", prompt="a")
        down.down = True  # 主库下线
        degraded = await log.append(actor="t", role="tenant-user", action="chat", model="m", prompt="b")
        assert degraded["id"] == 0

        rows = await log.iter_rows()
        assert len(rows) == 1  # 只有进链的那一行
        pending = await log.pending()
        assert pending == 1

        out = tmp_path / "with-pending.ndjson"
        export_to_file(out, rows=rows, pending=pending)
        meta = json.loads(out.read_text(encoding="utf-8").splitlines()[0])
        assert meta["pending"] == 1
        assert meta["count"] == 1
        assert audit_verify.verify([str(out)])["ok"] is True


def _fixed_rows():
    from gateway.audit.chain import compute_row_hash

    seed = "0" * 64
    rows = []
    for i, ts in enumerate([100.0, 200.0, 300.0], start=1):
        row = {"id": i, "ts": ts,
               "actor": "t", "role": "tenant-user", "action": "chat",
               "model": "m", "prompt_tokens": i, "tokens_out": i,
               "filter_verdict": "clean", "status": 200}
        row["prev_hash"] = seed
        row["row_hash"] = compute_row_hash(seed, row)
        seed = row["row_hash"]
        rows.append(row)
    return rows


class TestTimeWindow:
    async def test_window_is_half_open(self):
        rows = _fixed_rows()
        # 用 epoch 边界取值：since 含、until 不含
        log = AuditLog(FixedRowsBackend(rows))
        assert [r["id"] for r in await log.iter_rows(since=200.0)] == [2, 3]
        assert [r["id"] for r in await log.iter_rows(until=200.0)] == [1]
        assert [r["id"] for r in await log.iter_rows(since=200.0, until=300.0)] == [2]

    async def test_unrecognised_timestamp_is_skipped_not_zeroed(self):
        rows = _fixed_rows()
        rows[1]["ts"] = "not-a-time"
        log = AuditLog(FixedRowsBackend(rows))
        assert [r["id"] for r in await log.iter_rows(since=0.0)] == [1, 3]

    async def test_upper_id_is_respected(self, tmp_path):
        log = await _seed(4)
        rows = await log.iter_rows(upper_id=2)
        assert [r["id"] for r in rows] == [1, 2]


class TestMultiFileContinuation:
    async def test_split_export_uses_meta_chain(self, tmp_path):
        log = await _seed(4)
        rows = await log.iter_rows()
        part1 = tmp_path / "part1.ndjson"
        part2 = tmp_path / "part2.ndjson"
        export_to_file(part1, rows=rows[:2])
        export_to_file(part2, rows=rows[2:])
        # 后半件单独不成立：它的第一行指向前半件的末行，链是整体
        assert audit_verify.verify([str(part1)])["ok"] is True
        assert audit_verify.verify([str(part2)])["ok"] is False
        assert audit_verify.verify([str(part1), str(part2)])["ok"] is True

    async def test_out_of_order_files_are_rejected(self, tmp_path):
        log = await _seed(2)
        rows = await log.iter_rows()
        part1 = tmp_path / "p1.ndjson"
        part2 = tmp_path / "p2.ndjson"
        export_to_file(part1, rows=rows[:1])
        export_to_file(part2, rows=rows[1:])
        # 顺序颠倒时，要么报「与前件不接续」，要么报某件自身首行断裂——
        # 两种都说明「顺序错了」，断言只要不是通过即可，别把文案写死
        result = audit_verify.verify([str(part2), str(part1)])
        assert result["ok"] is False
        assert "接续" in result["reason"] or "prev_hash" in result["reason"]


class TestVerifierIndependence:
    def test_hash_implementation_matches_chain_module(self):
        row = {"ts": 1.5, "actor": "a", "prompt_tokens": 3, "status": 200,
               "prev_hash": "0" * 64, "row_hash": "ignored", "id": 9}
        assert audit_verify.compute_row_hash(row["prev_hash"], row) == chain_hash(row["prev_hash"], row)

    def test_script_imports_only_standard_library(self):
        source = (ROOT / "scripts" / "audit_verify.py").read_text(encoding="utf-8")
        imports = [ln.strip() for ln in source.splitlines()
                   if ln.startswith("import ") or ln.startswith("from ")]
        allowed = {"hashlib", "json", "sys", "typing", "from __future__"}
        for line in imports:
            head = line.split(" ")[1] if line.startswith("from ") else line.split(" ")[1]
            assert head in allowed or head == "__future__", line

    def test_broken_json_is_reported_not_guessed(self, tmp_path):
        bad = _write(tmp_path, "bad.ndjson", ['{"format_version": 1, "count": 1, "first_row_hash": null, "last_row_hash": null}',
                                              "not json"])
        result = audit_verify.verify([str(bad)])
        assert result["ok"] is False
        assert "JSON" in result["reason"]
