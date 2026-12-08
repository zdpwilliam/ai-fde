"""T17 离线导入脚本的测试（台账 E8 / E9）。

不用真模型：造一棵 3 个文件的假模型目录就够验证脚本的**失败语义**——
哈希不符不落盘、落盘后不一致要清理、切换失败要回滚、覆盖要留旧目录。
真模型那一轮是机时问题，不是逻辑问题；逻辑在这里钉死。
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "deploy" / "offline" / "import.sh"
HASH_TOOL = REPO / "deploy" / "offline" / "hash_tree.py"
def _find_bash() -> str | None:
    """优先环境变量，然后 Git Bash / MSYS。

    坑：Windows 上 `shutil.which("bash")` 命中的是 System32 里的 WSL 启动器，
    它对 `E:\\...` 这样的路径直接 E_ACCESSDENIED——用它跑脚本永远红。**必须跳过 system32。**
    """
    override = os.environ.get("AI_FDE_BASH")
    if override and pathlib.Path(override).exists():
        return override
    candidates = [
        # Git Bash 排第一：它的管道输出是 UTF-8；PATH 里那些 winux 包装器按控制台代码页吐字节
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        r"C:\msys64\usr\bin\bash.exe",
        shutil.which("bash"),
    ]
    for cand in candidates:
        if not cand or "system32" in cand.lower().replace("/", "\\"):
            continue
        if pathlib.Path(cand).exists():
            return cand
    return None


BASH = _find_bash()

pytestmark = pytest.mark.skipif(BASH is None, reason="需要 bash（Git Bash / MSYS，不要用 System32 的 WSL）")

sys.path.insert(0, str(HASH_TOOL.parent))
import hash_tree  # noqa: E402


def _model_dir(root: pathlib.Path) -> pathlib.Path:
    src = root / "stage" / "32b-awq"
    src.mkdir(parents=True)
    (src / "config.json").write_text('{"model_type": "qwen2"}\n', encoding="utf-8", newline="\n")
    (src / "tokenizer.json").write_text('{"vocab": []}\n', encoding="utf-8", newline="\n")
    (src / "model-00001.safetensors").write_bytes(b"\x00" * 64 + b"weights")
    subprocess.run(
        [sys.executable, str(HASH_TOOL), "manifest", str(src), "--out", str(src / "SHA256SUMS")],
        check=True,
        capture_output=True,
    )
    return src


def _run(*args: str, cwd: pathlib.Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [BASH, str(SCRIPT), *args],
        cwd=str(cwd or REPO),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


@pytest.fixture
def work(tmp_path):
    root = tmp_path / "lab"
    root.mkdir()
    src = _model_dir(root)
    return root, src


# ------------------------------------------------------------------ 哈希工具
def test_manifest_excludes_itself_and_verify_passes(work):
    _root, src = work
    lines = (src / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    assert "SHA256SUMS" not in (src / "SHA256SUMS").read_text(encoding="utf-8")
    assert len(lines) == 3
    report = hash_tree.verify(src, src / "SHA256SUMS")
    assert report["ok"] is True
    assert report["checked"] == 3


def test_verify_reports_missing_extra_and_mismatch(work):
    _root, src = work
    (src / "extra.bin").write_bytes(b"x")
    (src / "config.json").write_text("tampered\n", encoding="utf-8", newline="\n")
    (src / "tokenizer.json").unlink()
    report = hash_tree.verify(src, src / "SHA256SUMS")
    assert report["ok"] is False
    assert report["missing"] == ["tokenizer.json"]
    assert report["extra"] == ["extra.bin"]
    assert report["mismatch"] == ["config.json"]


def test_bad_manifest_line_is_fatal(tmp_path):
    bad = tmp_path / "SHA256SUMS"
    bad.write_text("not-a-hash  config.json\n", encoding="utf-8", newline="\n")
    with pytest.raises(ValueError, match="不是合法的清单行"):
        hash_tree.read_manifest(bad)


# -------------------------------------------------------------------- 导入
def test_dry_run_does_not_write(work):
    root, src = work
    dest = root / "models" / "32b-awq"
    res = _run("--from", str(src), "--to", str(dest), "--dry-run")
    assert res.returncode == 0, res.stderr
    assert "tree_sha256=" in res.stdout
    assert not dest.exists()


def test_happy_path_copies_and_records(work):
    root, src = work
    dest = root / "models" / "32b-awq"
    rec = root / "records"
    res = _run("--from", str(src), "--to", str(dest), "--record-dir", str(rec))
    assert res.returncode == 0, res.stderr + res.stdout
    assert (dest / "config.json").read_text(encoding="utf-8").strip() == '{"model_type": "qwen2"}'
    # 清单是元数据，不随权重落生产目录
    assert not (dest / "SHA256SUMS").exists()
    assert [p.parent.name for p in dest.parent.glob("*.partial.*")] == []
    record = json.loads(next(rec.glob("import-*.json")).read_text(encoding="utf-8"))
    assert record["status"] == "ok"
    assert record["files"] == 3
    assert record["tree_sha256"] == hash_tree.fingerprint(dest)
    assert record["operator"]


def test_tampered_source_is_refused_before_any_write(work):
    root, src = work
    (src / "model-00001.safetensors").write_bytes(b"\xff" * 32)
    dest = root / "models" / "32b-awq"
    res = _run("--from", str(src), "--to", str(dest))
    assert res.returncode == 3
    assert "[FAIL]" in res.stderr
    assert not dest.exists()
    assert not list(root.glob("models/*.partial.*"))


def test_existing_dest_needs_force(work):
    root, src = work
    dest = root / "models" / "32b-awq"
    dest.mkdir(parents=True)
    res = _run("--from", str(src), "--to", str(dest))
    assert res.returncode == 2
    assert "--force" in res.stderr


def test_force_keeps_old_dir(work):
    root, src = work
    dest = root / "models" / "32b-awq"
    dest.mkdir(parents=True)
    (dest / "config.json").write_text("old\n", encoding="utf-8", newline="\n")
    res = _run("--from", str(src), "--to", str(dest), "--force", "--record-dir", str(root / "rec"))
    assert res.returncode == 0, res.stderr + res.stdout
    assert (dest / "config.json").read_text(encoding="utf-8").strip() == '{"model_type": "qwen2"}'
    old = list(dest.parent.glob("32b-awq.rollback.*"))
    assert len(old) == 1
    assert (old[0] / "config.json").read_text(encoding="utf-8") == "old\n"


def test_missing_manifest_points_at_the_generator(work):
    root, src = work
    (src / "SHA256SUMS").unlink()
    res = _run("--from", str(src), "--to", str(root / "models" / "x"))
    assert res.returncode == 2
    assert "hash_tree.py manifest" in res.stderr


def test_help_and_no_crlf():
    res = _run("--help")
    assert res.returncode == 0
    assert "--dry-run" in res.stdout
    raw = SCRIPT.read_bytes()
    assert b"\r\n" not in raw, "脚本含 CRLF 会在 MSYS 的 for/case 里炸"
