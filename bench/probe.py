"""引擎探活：bench.run / bench.run_grid 共用的第一道门。

为什么单独成模块，而不是各 CLI 抄一份：
    连不上引擎时，所有延迟与吞吐都会变成 0 或伪失败，而这些 0 会被写进结果文件、
    再被报告当成「这格跑不动」。宁可在第一秒退出 2 并说清缺什么（决策 G2 的口径）。
"""

from __future__ import annotations

import sys

import httpx

from bench.client.stream import ClientConfig


async def probe_engine(cfg: ClientConfig, *, hint: str = "bash scripts/up.sh local") -> None:
    """打 /models 确认引擎在线。失败即 SystemExit(2)，绝不让压测跑在空气上。"""
    url = cfg.base_url.rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else None
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code >= 400:
            raise RuntimeError(f"{url} 返回 {resp.status_code}")
    except Exception as exc:  # noqa: BLE001 - 任何异常都表示「引擎不在」
        print(f"[FATAL] 连不上引擎 {url}\n  {type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"  先跑：{hint}", file=sys.stderr)
        raise SystemExit(2) from exc
