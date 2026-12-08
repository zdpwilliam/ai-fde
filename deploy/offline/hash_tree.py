#!/usr/bin/env python
"""离线模型导入的哈希工具（T17）。

只做三件事，每件都可离线跑、不联网：

    python deploy/offline/hash_tree.py manifest  ./stage/models/32b-awq
    python deploy/offline/hash_tree.py verify    ./stage/models/32b-awq ./stage/models/32b-awq/SHA256SUMS
    python deploy/offline/hash_tree.py fingerprint ./stage/models/32b-awq

为什么用本文件而不是 `sha256sum`：Windows/容器/摆渡机三种环境的 coreutils 行为不一致
（`sha256sum -c` 的路径分隔与换行都变过），而哈希错了整条证据链就没有意义。
这里的输出格式固定为 `<64位hex><两个空格><相对路径>`，路径一律用 `/`，按字节序排序。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

MANIFEST_NAME = "SHA256SUMS"
# 这些文件不进清单：清单自身（自指会死循环）与临时/锁文件
SKIP = {MANIFEST_NAME, ".gitkeep"}


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def iter_files(root: Path, *, skip: Iterable[str] = ()) -> List[Tuple[str, Path]]:
    """按相对路径排序返回 (posix 相对路径, 绝对路径)。"""
    skipped = set(SKIP) | set(skip)
    found: List[Tuple[str, Path]] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name in skipped:
                continue
            full = Path(dirpath) / name
            rel = full.relative_to(root).as_posix()
            if MANIFEST_NAME in rel.split("/"):
                continue
            found.append((rel, full))
    return sorted(found, key=lambda pair: pair[0])


def build_manifest(root: Path) -> List[str]:
    return [f"{sha256_file(full)}  {rel}" for rel, full in iter_files(root)]


def read_manifest(path: Path) -> Dict[str, str]:
    """容忍空行与注释；格式错的行直接抛——宁可停，也不要带着半张清单继续。"""
    entries: Dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or len(parts[0]) != 64:
            raise ValueError(f"{path}:{number} 不是合法的清单行：{raw!r}")
        digest, rel = parts[0].lower(), parts[1].lstrip("*").strip()
        entries[rel] = digest
    if not entries:
        raise ValueError(f"{path} 里没有任何条目")
    return entries


def verify(root: Path, manifest: Path) -> Dict[str, object]:
    """逐文件比对，返回三类差异。任何一类非空都算失败——不给自己留「差不多」。"""
    expected = read_manifest(manifest)
    actual = {rel: sha256_file(full) for rel, full in iter_files(root)}
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    mismatch = sorted(rel for rel in set(expected) & set(actual) if expected[rel] != actual[rel])
    return {
        "ok": not (missing or extra or mismatch),
        "checked": len(expected),
        "missing": missing,
        "extra": extra,
        "mismatch": mismatch,
        "mismatch_detail": [
            {"path": rel, "expected": expected[rel][:16], "actual": actual[rel][:16]}
            for rel in mismatch[:10]
        ],
    }


def fingerprint(root: Path) -> str:
    """整棵树的指纹：把逐文件清单再哈希一次。用于记录「这次导入的是哪一版」。"""
    lines = build_manifest(root)
    digest = hashlib.sha256()
    for line in lines:
        digest.update(line.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _cmd_manifest(args: argparse.Namespace) -> int:
    root = Path(args.path)
    if not root.is_dir():
        print(f"[FATAL] 不是目录：{root}", file=sys.stderr)
        return 2
    lines = build_manifest(root)
    if not lines:
        print(f"[FATAL] 目录里没有可校验的文件：{root}", file=sys.stderr)
        return 2
    text = "\n".join(lines) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8", newline="\n")
        print(f"[OK] {len(lines)} 个文件 → {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    try:
        report = verify(Path(args.path), Path(args.manifest))
    except ValueError as exc:
        print(f"[FATAL] {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"[{'OK' if report['ok'] else 'FAIL'}] 校验 {report['checked']} 个文件")
        for kind, label in (("missing", "缺失"), ("extra", "多出"), ("mismatch", "哈希不符")):
            rows = report[kind]  # type: ignore[index]
            if rows:
                print(f"  {label}：{len(rows)} 个（列前 10）")
                for rel in rows[:10]:
                    print(f"    - {rel}")
        for row in report["mismatch_detail"]:  # type: ignore[index]
            print(f"    ! {row['path']}: 清单 {row['expected']}… 实际 {row['actual']}…")
    return 0 if report["ok"] else 1


def _cmd_fingerprint(args: argparse.Namespace) -> int:
    root = Path(args.path)
    if not root.is_dir():
        print(f"[FATAL] 不是目录：{root}", file=sys.stderr)
        return 2
    print(fingerprint(root))
    return 0


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description="离线模型导入的哈希工具")
    sub = parser.add_subparsers(dest="command", required=True)

    man = sub.add_parser("manifest", help="生成 SHA256SUMS")
    man.add_argument("path")
    man.add_argument("--out", default=None)
    man.set_defaults(func=_cmd_manifest)

    ver = sub.add_parser("verify", help="按清单逐文件校验")
    ver.add_argument("path")
    ver.add_argument("manifest")
    ver.add_argument("--json", action="store_true")
    ver.set_defaults(func=_cmd_verify)

    fin = sub.add_parser("fingerprint", help="整棵树指纹")
    fin.add_argument("path")
    fin.set_defaults(func=_cmd_fingerprint)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
