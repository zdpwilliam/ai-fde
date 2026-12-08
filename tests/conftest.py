"""pytest 公共配置。

1. 把仓库根加入 sys.path，使 `import bench.* / analysis.*` 生效（本仓库不是可安装包）。
2. 覆盖内置 `tmp_path` fixture。

沙箱限制（实测结论，别再踩）：
- pytest 内置 tmp_path 走 `make_numbered_dir_with_cleanup` → `OSError: could not create
  numbered dir with prefix ... after 20 tries`。
- `tempfile.mkdtemp()` 在 Windows 下会给新目录设独占 ACL（mode 0o700），沙箱进程写入时报
  `PermissionError: [Errno 13]`。
- `os.makedirs()` 建出的目录继承父目录 ACL，写入正常。
所以这里用 os.makedirs + uuid 后缀，绕开两条限制。
"""

import asyncio
import os
import shutil
import sys
import uuid
from pathlib import Path

import pytest

# Windows 上 asyncio 默认用 ProactorEventLoop，而 psycopg 的异步驱动只支持
# SelectorEventLoop（它要挂 epoll/kqueue 语义）。uvicorn 在 win32 上会自己切到
# Selector 策略，但 pytest 直接建 loop，不会切——于是 PG 后端在测试里恒定失败，
# 且失败信息长得像「连不上库」。这里在导入期把策略换掉，让真库集成测试能真跑。
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# 单元测试必须与「这台机器上碰巧配了什么」无关。
#
# `build_server()` 是「地址即开关」：PG_DSN 非空就装 PG 后端、REDIS_URL 非空就装
# Redis 共享账本。这在部署时正是我们要的，但在测试里是陷阱——开发机上 export
# 过一次 PG_DSN，之后跑单元测试就会静默换成真后端：断言「读内存后端的行」直接
# 变成 AttributeError，而真库集成测试却因为同一个变量以为自己在跑真库。
#
# 真库集成测试（tests/test_audit_pg_integration.py / tests/test_limit_redis_integration.py）
# 直接构造 PgAuditBackend / RedisBucketStore，不经过 build_server——所以它们可以
# 用**另一个名字**取地址（AI_FDE_TEST_PG_DSN / AI_FDE_TEST_REDIS_URL），
# 而单元测试看到的世界里这两个部署变量根本不存在。
#
# 于是这里：先把原值搬到测试专用名字，再从环境里删掉部署用的名字。
# 集成测试还要额外的显式开关 AI_FDE_RUN_DB_INTEGRATION=1 才跑——避免有人
# 在装了生产 DSN 的机器上随手一跑 pytest 就连上去。
_UNIT_ONLY_ENV = (
    "PG_DSN",
    "REDIS_URL",
    "AUDIT_QUEUE_URL",
    "VLLM_BASE_URL",
    "BF16_BASE_URL",
    "ROUTE_WEIGHTS",
    # 长期钥匙同理：开发机上 export 过一把真钥匙，单测里的「未知钥匙应 401」
    # 就会变成 200——那是测试在证明别人的配置，不是证明代码。
    "API_KEYS",
)
_ALIAS_ENV = {
    "PG_DSN": "AI_FDE_TEST_PG_DSN",
    "REDIS_URL": "AI_FDE_TEST_REDIS_URL",
}
for _src, _dst in _ALIAS_ENV.items():
    _value = os.environ.get(_src)
    if _value and not os.environ.get(_dst):
        os.environ[_dst] = _value
for _name in _UNIT_ONLY_ENV:
    os.environ.pop(_name, None)

# 待补台账也要隔离：默认目录是仓根的 `./.spool`，而单元测试里的失败请求
# 会往那里写降级记录——于是「开发机上跑过一次带 PG_DSN 的测试」之后，
# `/v1/audit/verify` 的 pending 永远是 6（不是 0），测试与真实数据互相污染。
# 这里给单测指一个专属目录，测完可清；锁目录同理（必须也在本地盘）。
_UNIT_SPOOL_DIR = REPO_ROOT / ".pytest-spool"
_UNIT_SPOOL_LOCK_DIR = REPO_ROOT / ".pytest-spool-locks"
os.environ["AUDIT_SPOOL_DIR"] = str(_UNIT_SPOOL_DIR)
os.environ["AUDIT_SPOOL_LOCK_DIR"] = str(_UNIT_SPOOL_LOCK_DIR)

_TMP_ROOT = REPO_ROOT / "runs"


@pytest.fixture
def tmp_path():
    """替代 pytest 内置实现：os.makedirs（继承 ACL）+ uuid，避开编号目录与 mkdtemp 的 ACL 问题。"""
    _TMP_ROOT.mkdir(parents=True, exist_ok=True)
    path = _TMP_ROOT / f"pytest-{uuid.uuid4().hex[:8]}"
    path.mkdir(parents=True, exist_ok=False)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
