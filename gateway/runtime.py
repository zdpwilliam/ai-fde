"""跨平台的异步运行时垫片：让「能跑」不只发生在 pytest 里。

## 为什么需要这个文件

psycopg 的异步驱动**不支持 Windows 的 ProactorEventLoop**（Python 3.8 起的默认策略）。
单测里 `tests/conftest.py` 在导入期切了 `WindowsSelectorEventLoopPolicy()`，所以测试是绿的；
但**部署**时没有 conftest——`uvicorn gateway.main:app` 与 `python scripts/audit_worker.py`
都会落在 Proactor 上，症状不是崩溃，而是审计池连不上：

    error connecting in 'pool-1': Psycopg cannot use the 'ProactorEventLoop' to run in async mode.

此时网关**仍然返回 200**（账进了 Redis 队列，durability 没丢），但 `X-Gateway-Audit-Id: 0`，
PG 表里一行都不长。看起来成功，实际是降级——这是最难查的那种故障，所以入口必须自己切。

## 用法

每个进程入口在跑 asyncio **之前**调一次（Linux 上是 no-op，不改变部署行为）：

    from gateway.runtime import use_selector_loop_if_windows
    use_selector_loop_if_windows()
"""

from __future__ import annotations

import asyncio
import sys


def use_selector_loop_if_windows() -> bool:
    """Windows 上把事件循环策略换成 Selector；返回是否真的切了。

    幂等：已经是 Selector 策略时直接返回 False，不重复设置。
    """
    if sys.platform != "win32":  # pragma: no cover - 在 Linux 上永远不会进
        return False

    policy = asyncio.get_event_loop_policy()
    # WindowsSelectorEventLoopPolicy 只存在于 win32
    selector_policy = getattr(asyncio, "WindowsSelectorEventLoopPolicy", None)
    if selector_policy is None:  # pragma: no cover - 理论上走不到
        return False
    if isinstance(policy, selector_policy):
        return False

    asyncio.set_event_loop_policy(selector_policy())
    return True
