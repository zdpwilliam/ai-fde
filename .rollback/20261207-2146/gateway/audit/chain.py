"""审计哈希链的纯函数部分。

设计：
- 每一行带 `prev_hash`（上一行的 row_hash）与 `row_hash`（本行内容的摘要）。
- row_hash = SHA256(prev_hash + 规范化序列化后的行内容)。
- 于是「改内容」→ 本行 row_hash 对不上；「删中间行」→ 下一行 prev_hash 对不上；
  「末尾插一行」→ 没重算链就对不上。
- 这不是防篡改（拿到库的人可以整链重算），而是「篡改无法静默」——
  定期把链尾 hash 抄到外部（日志系统 / 打印 / 另一个库）才构成真正的锚点。
"""

import hashlib
import json
from typing import Any, Dict

__all__ = ["GENESIS", "sha256_text", "canonical_json", "compute_row_hash"]

GENESIS = "0" * 64


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(payload: Dict[str, Any]) -> str:
    """键排序 + 无多余空格 + 不转义中文，保证跨进程/跨语言可复现。"""
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


# id 由存储层在算完哈希之后才分配，因此不能进哈希；否则计算时与校验时的字段集合
# 不同，整条链必然「自证有罪」。id 跳号由 prev_hash 链负责发现（删行必断）。
# 计费四列不进哈希（D126）：价目是可配置的业务参数，改一次价就会让全部旧账
# 「验不过」。哈希要守住的是「这行内容没被改过」，不是「当时单价是多少」。
# 注意：`scripts/audit_verify.py` 必须保持同一份排除集，否则导出件复算必断。
BILLING_COLUMNS = ("cost_micros", "price_in_micros", "price_out_micros", "cost_status")
_NON_HASHED = frozenset({"row_hash", "id", *BILLING_COLUMNS})


def compute_row_hash(prev_hash: str, row: Dict[str, Any]) -> str:
    """对「本行内容 + 上一行哈希」求摘要。row_hash 与存储层 id 不参与。"""
    body = {k: v for k, v in row.items() if k not in _NON_HASHED}
    return sha256_text(prev_hash + canonical_json(body))
