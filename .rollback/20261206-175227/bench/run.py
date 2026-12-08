"""压测 CLI。

    python -m bench.run --profile realistic --mode sweep --qps 1,2,4,8 --tier standard
    python -m bench.run --profile prefix_heavy --mode stage --qps-value 8 --duration 600

没有引擎时会立刻失败并告诉你缺什么，而不是跑出一堆 0。
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from bench.client.stream import ClientConfig, StreamClient
from bench.profiles import PROFILES, get_profile
from bench.sla import SLA_TIERS, evaluate, find_knee
from bench.stage import run_stage, sweep

RESULTS = Path(__file__).resolve().parent / "results"


def _parse_args(argv=None):
    p = argparse.ArgumentParser(prog="bench.run", description="压测执行器")
    p.add_argument("--base-url", default=os.getenv("VLLM_BASE_URL", "http://127.0.0.1:8000"))
    p.add_argument("--model", default=os.getenv("VLLM_MODEL", "Qwen2.5-32B-Instruct-AWQ"))
    p.add_argument("--api-key", default=os.getenv("VLLM_API_KEY", ""))
    p.add_argument("--profile", choices=sorted(PROFILES), default="realistic")
    p.add_argument("--mode", choices=["sweep", "stage"], default="sweep")
    p.add_argument("--qps", default="1,2,4,8,16", help="sweep 模式的档位，逗号分隔")
    p.add_argument("--qps-value", type=float, default=8.0, help="stage 模式的单档 qps")
    p.add_argument("--tier", choices=sorted(SLA_TIERS), default="standard")
    p.add_argument("--duration", type=float, default=120.0, help="每档持续秒数")
    p.add_argument("--concurrency", type=int, default=64)
    p.add_argument("--n", type=int, default=2000, help="请求池大小")
    p.add_argument("--seed", type=int, default=20261202)
    p.add_argument("--out", default="", help="输出 jsonl 路径，默认 bench/results/<时间戳>.jsonl")
    return p.parse_args(argv)


async def _probe(cfg: ClientConfig) -> None:
    """先探活。省得在一堆伪失败里猜是引擎没起还是客户端写错。"""
    import httpx

    url = cfg.base_url.rstrip("/") + "/models"
    try:
        async with httpx.AsyncClient(timeout=5.0) as c:
            r = await c.get(url, headers={"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else None)
        if r.status_code >= 400:
            raise RuntimeError(f"{url} 返回 {r.status_code}")
    except Exception as exc:  # noqa: BLE001
        print(f"[FATAL] 连不上引擎 {url}\n  {type(exc).__name__}: {exc}", file=sys.stderr)
        print("  先跑：bash scripts/up.sh local", file=sys.stderr)
        raise SystemExit(2) from exc


async def _run(args) -> int:
    cfg = ClientConfig(args.base_url, args.model, api_key=args.api_key)
    await _probe(cfg)

    profile = get_profile(args.profile)
    specs = profile.sample(args.n, seed=args.seed)
    sla = SLA_TIERS[args.tier]

    out = Path(args.out) if args.out else RESULTS / f"{args.profile}-{args.tier}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)

    client = StreamClient(cfg)
    await client.start()
    try:
        send = client.one
        if args.mode == "sweep":
            tiers = [float(x) for x in args.qps.split(",") if x.strip()]
            results = await sweep(
                send, specs, sla, tiers=tiers,
                duration_s=args.duration, concurrency=args.concurrency,
            )
            points = [(r.qps, r.report.passed) for r in results]
            knee = find_knee(points) if points else 0.0
            with out.open("a", encoding="utf-8") as fh:
                for r in results:
                    fh.write(json.dumps(r.as_row(), ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            print(f"拐点 qps = {knee:.2f}（{args.tier} 档，写 {out}）")
            for r in results:
                print(
                    f"  qps={r.qps:>6.2f} 通过={r.report.passed!s:<5} "
                    f"ttft_p95={r.report.ttft_p95_ms:>8.1f}ms "
                    f"tpot_p95={r.report.tpot_p95_ms:>7.1f}ms "
                    f"err={r.report.error_rate:.2%}"
                )
            return 0 if knee > 0 else 1

        result = await run_stage(
            send, specs, sla, qps=args.qps_value,
            duration_s=args.duration, concurrency=args.concurrency,
        )
        with out.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(result.as_row(), ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        print(json.dumps(result.as_row(), ensure_ascii=False, indent=2))
        return 0 if result.report.passed else 1
    finally:
        await client.close()


def main(argv=None) -> int:
    args = _parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
