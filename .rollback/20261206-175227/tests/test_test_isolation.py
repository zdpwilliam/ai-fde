"""测试自身的隔离性：单元测试不能被「这台机器上碰巧配了什么」影响。

为什么这是测试：部署用的是「地址即开关」（`PG_DSN` 非空即装真后端、
`REDIS_URL` 非空即装共享账本）。这在部署时正是我们要的；但如果单元测试也看得见
这些变量，开发机上 export 过一次之后，单测就会静默连到真库/真 Redis——
断言「读内存后端的行」会炸成 `AttributeError: 'PgAuditBackend' object has no
attribute '_rows'`，而真库集成测试又会因为同一个变量以为自己在跑真库。

这两种「看起来像别的 bug」的问题，都源于测试没有隔离自己。
"""

from __future__ import annotations

import os

from gateway.audit.store import InMemoryAuditBackend
from gateway.main import build_server


def test_unit_tests_never_see_deployment_env():
    """部署用的地址变量在单元测试里必须不存在。"""
    for name in ("PG_DSN", "REDIS_URL", "AUDIT_QUEUE_URL"):
        assert name not in os.environ, (
            f"{name} 在单元测试里可见：build_server 会静默换成真后端"
        )


def test_build_server_uses_in_memory_backend_without_env():
    """没有 PG_DSN 时审计后端就是内存后端（单测断言读的就是它）。"""
    srv = build_server()
    assert isinstance(srv.audit._backend, InMemoryAuditBackend)


def test_spool_points_at_a_test_specific_directory():
    """待补台账也要隔离：默认目录是仓根 `./.spool`，会把测试数据留进工作区。"""
    from gateway.audit.spool import AuditSpool

    spool = AuditSpool(os.environ["AUDIT_SPOOL_DIR"])
    assert "pytest-spool" in str(spool.directory)
