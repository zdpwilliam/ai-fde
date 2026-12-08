"""端点字面量（唯一出处）。

`fallback`（规则）与 `weights`（权重）都要用它，而两者互相 import 会成环，
所以把常量单独放进一个不依赖任何模块的小单元。
"""

ENDPOINT_AWQ = "awq"
ENDPOINT_BF16 = "bf16"

__all__ = ["ENDPOINT_AWQ", "ENDPOINT_BF16"]
