"""压测负载 profile 注册表。

四种 profile 对应决策 C3：
- fixed        定长基线，用来和公开 benchmark 对齐
- realistic    真实分布，带长尾与部分 system prompt 复用
- prefix_heavy 高复用（90% 共享 800 token system prompt），量化 prefix cache 收益
- mixed        混合长尾，专门用来打穿 SLA
"""
from bench.profiles.base import RequestSpec
from bench.profiles.specs import (
    FixedProfile,
    MixedProfile,
    PrefixHeavyProfile,
    RealisticProfile,
)

PROFILES = {
    "fixed": FixedProfile(),
    "realistic": RealisticProfile(),
    "prefix_heavy": PrefixHeavyProfile(),
    "mixed": MixedProfile(),
}


def get_profile(name: str):
    """取 profile；未知名字显式抛 KeyError，避免压错负载还以为是环境问题。"""
    try:
        return PROFILES[name]
    except KeyError:
        raise KeyError(f"未知 profile: {name!r}，可用: {sorted(PROFILES)}") from None


__all__ = ["PROFILES", "RequestSpec", "get_profile"]
