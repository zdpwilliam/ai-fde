"""网关启动器：先把事件循环切成 Selector（Windows），再交给 uvicorn。

用法：
    python scripts/serve.py                       # 127.0.0.1:8080
    python scripts/serve.py --host 0.0.0.0 --port 8080
    python scripts/serve.py --log-level info

为什么不直接 `uvicorn gateway.main:app`：Windows 上默认 ProactorEventLoop，psycopg
异步驱动连不上 PG，审计会静默降级（返回 200 但 X-Gateway-Audit-Id: 0）。详见
gateway/runtime.py 的说明。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 允许从任意目录 `python scripts/serve.py`
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402

from gateway.runtime import use_selector_loop_if_windows  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="起网关（本地验收/单机部署用）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--log-level", default="warning")
    args = parser.parse_args(argv)

    switched = use_selector_loop_if_windows()
    if switched:
        print("[serve] Windows: 事件循环已切到 Selector（psycopg 异步驱动要求）", flush=True)

    uvicorn.run("gateway.main:app", host=args.host, port=args.port, log_level=args.log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
