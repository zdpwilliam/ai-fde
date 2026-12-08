"""真库集成测试：只有显式开启且配了 `PG_DSN` 才跑。

为什么单独一个文件：本机没有可用的 PG（docker 在沙箱里连不上），
把「发出去的 SQL 形状」和「真库上的行为」混在一处，会导致没库的环境里
一半断言永远不执行却看起来全绿。

为什么还要一个显式开关（`AI_FDE_RUN_DB_INTEGRATION=1`）与专用变量名
（`AI_FDE_TEST_PG_DSN`）：`build_server()` 是「地址即开关」——PG_DSN 非空就装真后端。
开发机上 export 过一次 PG_DSN 之后，**单元测试**就会静默连到真库（断言「读内存
后端的行」直接炸成 AttributeError）。conftest 因此把部署用的 PG_DSN 搬到这个
专用变量名、再从环境里删掉；这里则相反：显式开启才读。

    AI_FDE_RUN_DB_INTEGRATION=1 AI_FDE_TEST_PG_DSN='postgresql://lab:pass@127.0.0.1:5432/lab' \
        .venv/Scripts/python.exe -m pytest tests/test_audit_pg_integration.py -q
"""

from __future__ import annotations

import os
import time
import uuid

import pytest

from gateway.audit.pg import PgAuditBackend
from gateway.audit.store import AuditLog

_ENABLED = os.environ.get("AI_FDE_RUN_DB_INTEGRATION") == "1"
DSN = (
    os.environ.get("AI_FDE_TEST_PG_DSN")
    or os.environ.get("PG_DSN")
    or ""
).strip()
pytestmark = pytest.mark.skipif(
    not (_ENABLED and DSN),
    reason="未显式开启真库集成测试（AI_FDE_RUN_DB_INTEGRATION=1）或未配置 AI_FDE_TEST_PG_DSN",
)


def _row(actor: str, **over):
    now = time.time()
    row = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now)),
        "request_id": f"it-{uuid.uuid4().hex[:12]}",
        "actor": actor,
        "role": "tenant-user",
        "action": "chat",
        "model": "qwen32b-awq",
        "prompt_tokens": 7,
        "tokens_out": 3,
        "tokens_source": "upstream",
        "prompt_sha256": "a" * 64,
        "prompt_excerpt": "hi",
        "output_sha256": "b" * 64,
        "filter_verdict": "clean",
        "status": 200,
        "client_ip": None,
        "cost_micros": 0,
        "price_in_micros": 0,
        "price_out_micros": 0,
        "cost_status": "not_billed",
        "prompt_text": None,
        "output_text": None,
    }
    row.update(over)
    return row


@pytest.fixture
async def backend():
    """必须用 async fixture：在测试自己的 loop 里关闭连接池。

    用同步 fixture + asyncio.run(close()) 会在**另一个** loop 里关池，
    而连接池是在测试的 loop 里建的——于是关池时挂起，teardown 报
    CancelledError，看起来像测试失败，其实是被测代码没问题。
    """
    be = PgAuditBackend(DSN, pool_max=2)
    await be.start()
    try:
        yield be
    finally:
        await be.close()


@pytest.mark.asyncio
async def test_chain_is_continuous_and_ids_exist(backend):
    log = AuditLog(backend)
    actor = f"it-{uuid.uuid4().hex[:8]}"
    ids = []
    for _ in range(3):
        row = await log.append(
            actor=actor, role="tenant-user", action="chat", model="m",
            prompt="p", output="o", tokens_in=1, tokens_out=1,
            status=200, filter_verdict="clean",
        )
        ids.append(row["id"])
    assert ids == sorted(ids), "id 必须单调，且由库里回填"

    report = await log.verify_chain()
    assert report.ok, report.reason
    assert report.checked >= 3
    assert report.last_id >= ids[-1]


@pytest.mark.asyncio
async def test_same_request_id_is_not_charged_twice(backend):
    log = AuditLog(backend)
    actor = f"it-{uuid.uuid4().hex[:8]}"
    rid = f"it-dup-{uuid.uuid4().hex[:8]}"
    first = await log.append(
        actor=actor, role="tenant-user", action="chat", model="m",
        prompt="p", output="o", tokens_in=1, tokens_out=1,
        status=200, filter_verdict="clean", request_id=rid,
    )
    second = await log.append(
        actor=actor, role="tenant-user", action="chat", model="m",
        prompt="p", output="o", tokens_in=1, tokens_out=1,
        status=200, filter_verdict="clean", request_id=rid,
    )
    assert first["id"] == second["id"], "同 request_id 必须落到同一行"

    total = await log.aggregate_usage(actor=actor)
    assert total["requests"] == 1


@pytest.mark.asyncio
async def test_export_meta_matches_rows(backend):
    log = AuditLog(backend)
    actor = f"it-{uuid.uuid4().hex[:8]}"
    for _ in range(2):
        await log.append(
            actor=actor, role="tenant-user", action="chat", model="m",
            prompt="p", output="o", tokens_in=1, tokens_out=1,
            status=200, filter_verdict="clean",
        )
    upper = await log.snapshot_id()
    meta = await log.export_meta(upper_id=upper)
    rows = [row async for row in log.stream_rows(upper_id=upper)]
    assert meta["count"] == len(rows) >= 2
    assert meta["last_row_hash"] == rows[-1]["row_hash"]
