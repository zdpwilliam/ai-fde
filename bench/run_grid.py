"""T6: 二维网格批量执行 CLI（决策 C4）。

    python -m bench.run_grid --dry-run           # 先看这一轮要烧多少机时、跑哪些格
    bash scripts/grid.sh                         # 真跑（约 3 小时，需 GPU 与 Docker）
    .venv/Scripts/python.exe -m analysis.summarize   # 汇总成 summary.csv

每格的流程：改 env → docker compose 强制重建容器（约 4 分钟权重加载）→ 等 /health
→ 阶梯加压找拐点 → 收口写 final 行。崩在任何一档，已跑完的档位都留在盘上，
下次 --resume（默认开）只补没写 final 的格子。

这一层的所有 IO 都是「真机动作」，所以离线测试只覆盖纯函数与编排逻辑
（tests/test_grid_sweep.py / tests/test_grid_config.py）；容器的行为靠护栏脚本
scripts/grid.sh 与 docs/01-infer-engine-lab.md §8 的操作步骤兜。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import httpx

from analysis.summarize import DEFAULT_OUT as DEFAULT_CSV
from analysis.summarize import write_summary
from bench.client.stream import ClientConfig, StreamClient
from bench.grid_config import DEFAULT_GRID, compose_env, load_grid
from bench.matrix import Cell, run_grid_sweep
from bench.probe import probe_engine
from bench.profiles import get_profile
from bench.sla import SLA_TIERS

RESULTS = Path("bench/results")
COMPOSE_FILE = Path("deploy/docker-compose.yml")
VLLM_SERVICE = "vllm-awq"
PROFILE = "cloud"  # deploy/docker-compose.yml 里 vllm-awq 所属的 compose profile
RESTART_BUDGET_S = 240.0  # 每次重建容器加载 AWQ 权重约 4 分钟（实测见 docs/01 §6）
HEALTH_TIMEOUT_S = 600.0


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="bench.run_grid",
        description="二维网格批量执行：每格重启引擎 → 阶梯找拐点 → 每格一份 jsonl",
    )
    p.add_argument("--grid", default=str(DEFAULT_GRID), help="网格配置路径")
    p.add_argument("--base-url", default=os.getenv("VLLM_BASE_URL", "http://127.0.0.1:8000"))
    p.add_argument("--model", default=os.getenv("VLLM_MODEL", "Qwen2.5-32B-Instruct-AWQ"))
    p.add_argument("--api-key", default=os.getenv("VLLM_API_KEY", ""))
    p.add_argument("--out-dir", default=str(RESULTS), help="每格 jsonl 的输出目录")
    p.add_argument("--csv", default=str(DEFAULT_CSV), help="汇总 CSV 路径")
    p.add_argument("--profile", default="", help="覆盖 grid.yaml 里的 profile（仅调试用）")
    p.add_argument("--tiers", default="", help="覆盖 grid.yaml 里的档位，逗号分隔（仅调试用）")
    p.add_argument("--compose-file", default=str(COMPOSE_FILE))
    p.add_argument("--service", default=VLLM_SERVICE)
    p.add_argument("--no-resume", action="store_true", help="忽略已有 final 行，全部重跑")
    p.add_argument("--dry-run", action="store_true", help="只打印这一轮要跑什么、要多少机时")
    return p.parse_args(argv)


def compose_command(cell: Cell, *, compose_file: Path, service: str) -> List[str]:
    """重建容器的命令。--force-recreate 是必须的：env 改了不重建，12 格会跑成同一格。"""
    return [
        "docker", "compose", "-f", str(compose_file),
        "--profile", PROFILE,
        "up", "-d", "--force-recreate", service,
    ]


def compose_up(cell: Cell, *, compose_file: Path, service: str) -> None:
    cmd = compose_command(cell, compose_file=compose_file, service=service)
    env = dict(os.environ)
    env.update(compose_env(cell))
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-4:]
        raise RuntimeError(
            f"docker compose 重建失败（rc={proc.returncode}）: " + " | ".join(tail)
        )


async def wait_health(base_url: str, *, timeout_s: float = HEALTH_TIMEOUT_S) -> None:
    """轮询 /health。超时就把 URL 与秒数写进异常 —— 报告里要能区分「引擎没起」与「这格跑不动」。"""
    url = base_url.rstrip("/") + "/health"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    async with httpx.AsyncClient(timeout=5.0) as client:
        while loop.time() < deadline:
            try:
                resp = await client.get(url)
                if resp.status_code < 400:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(5.0)
    raise TimeoutError(f"{url} 未在 {timeout_s:.0f}s 内就绪")


def _free_g() -> Optional[Dict[str, int]]:
    exe = shutil.which("free")
    if exe is None:
        return None
    proc = subprocess.run([exe, "-g"], capture_output=True, text=True, timeout=5)
    for line in proc.stdout.splitlines():
        if line.startswith("Mem:"):
            parts = line.split()
            return {"total_gb": int(parts[1]), "used_gb": int(parts[2]), "free_gb": int(parts[3])}
    return None


def _gpu_used_mb() -> Optional[List[int]]:
    exe = shutil.which("nvidia-smi")
    if exe is None:
        return None
    proc = subprocess.run(
        [exe, "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
        capture_output=True, text=True, timeout=10,
    )
    out: List[int] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            out.append(int(line))
    return out or None


def host_probe(cell: Cell) -> Dict[str, Any]:
    """每格开工前记一次宿主机水位：残留显存会让后一格数字偏低而没人发现。"""
    info: Dict[str, Any] = {}
    errors: List[str] = []

    try:
        info["free_g"] = _free_g()
        if info["free_g"] is None:
            errors.append("free 不可用（Windows 或精简镜像无此命令）")
    except Exception as exc:  # noqa: BLE001 - 探针失败不该拦住压测
        errors.append(f"free 失败: {type(exc).__name__}: {exc}")

    try:
        info["gpu_used_mb"] = _gpu_used_mb()
        if info["gpu_used_mb"] is None:
            errors.append("nvidia-smi 不可用（无 NVIDIA 驱动或非本机 GPU）")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"nvidia-smi 失败: {type(exc).__name__}: {exc}")

    info["errors"] = errors or None
    return info


def estimated_hours(cells: int, tiers: int, duration_s: float) -> float:
    """只算阶梯扫描（档位时长 + 每格一次权重加载）。

    不含 C2 的 600s 定压确认 —— 那一步在拐点出来之后单独跑，
    两段加起来才是台账 C4 的「每格约 25 分钟」。
    """
    return cells * (tiers * duration_s + RESTART_BUDGET_S) / 3600.0


def _dry_run(grid) -> None:
    print(f"exp={grid.exp} profile={grid.profile} sla={grid.sla} 档位={list(grid.tiers)}")
    print(f"{len(grid.cells)} 格 × {len(grid.tiers)} 档 × {grid.duration_s:.0f}s"
          f" ≈ {estimated_hours(len(grid.cells), len(grid.tiers), grid.duration_s):.1f} 小时"
          f"（仅阶梯扫描，含每格 {RESTART_BUDGET_S / 60:.0f} 分钟权重加载；"
          f"加 C2 的 600s 定压确认后对齐台账 C4 的 ≈5 小时）")
    for cell in grid.cells:
        env = " ".join(f"{k}={v}" for k, v in compose_env(cell).items())
        print(f"  {cell.key:<28} {env}")
    print("\n未执行任何动作（--dry-run）。真跑：bash scripts/grid.sh")


async def _run(args: argparse.Namespace) -> int:
    grid = load_grid(args.grid)
    profile_name = args.profile or grid.profile
    tiers: Sequence[float] = (
        tuple(float(x) for x in args.tiers.split(",") if x.strip()) if args.tiers else grid.tiers
    )
    sla = SLA_TIERS[grid.sla]
    specs = get_profile(profile_name).sample(grid.n, seed=grid.seed)

    cfg = ClientConfig(args.base_url, args.model, api_key=args.api_key)
    await probe_engine(cfg)

    client = StreamClient(cfg)
    await client.start()
    try:
        summaries = await run_grid_sweep(
            grid.cells,
            reconfigure=lambda cell: asyncio.to_thread(
                compose_up, cell, compose_file=Path(args.compose_file), service=args.service
            ),
            wait_ready=lambda cell: wait_health(args.base_url),
            send=client.one,
            specs=specs,
            sla=sla,
            tiers=tiers,
            duration_s=grid.duration_s,
            concurrency=grid.concurrency,
            out_dir=args.out_dir,
            exp=grid.exp,
            profile=profile_name,
            probe=host_probe,
            resume=not args.no_resume,
        )
    finally:
        await client.close()

    print(f"\n{grid.exp} / {profile_name} / {sla.name}：{len(summaries)} 格")
    print(f"  {'seqs':>6} {'btok':>6} {'knee':>6}  {'passed':<7} note")
    for s in summaries:
        note = "（已收口，未重跑）" if s.reused else (s.error or "")
        print(f"  {s.cell.max_num_seqs:>6} {s.cell.max_num_batched_tokens:>6} "
              f"{s.knee_qps:>6.2f}  {str(s.passed):<7} {note}")

    passed = sum(1 for s in summaries if s.passed)
    csv_path = write_summary(args.out_dir, args.csv)
    print(f"\n通过 {passed}/{len(summaries)} 格 → {args.csv}（{csv_path} 行）")
    if passed == 0:
        print("[WARN] 没有一格达标：先确认引擎起来且 SLA 档位没打错（docs/01 §6）", file=sys.stderr)
        return 1
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.dry_run:
        _dry_run(load_grid(args.grid))
        return 0
    return asyncio.run(_run(args))


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    raise SystemExit(main())
