"""RBAC：角色 → 权限集合。

四角色由决策 E2 固定：admin / auditor / tenant-user / readonly。
设计要点：权限是枚举而不是字符串常量散落各处，拼错立刻 AttributeError；
角色是字符串（来自 JWT claims），未知角色返回空集而非抛错——认证层已拦住，
授权层只需「没有权限」这一个结果。
"""

from enum import Enum
from typing import Dict, FrozenSet

__all__ = [
    "Permission",
    "PermissionDenied",
    "ALL_PERMISSIONS",
    "grants_for",
    "role_has",
    "require",
]


class Permission(str, Enum):
    INFER_WRITE = "infer:write"
    MODEL_READ = "model:read"
    AUDIT_READ = "audit:read"
    AUDIT_VERIFY = "audit:verify"
    USER_MANAGE = "user:manage"
    SETTINGS_WRITE = "settings:write"
    USAGE_READ = "usage:read"


ALL_PERMISSIONS: FrozenSet[Permission] = frozenset(Permission)

_GRANTS: Dict[str, FrozenSet[Permission]] = {
    "admin": ALL_PERMISSIONS,
    "auditor": frozenset(
        {Permission.AUDIT_READ, Permission.AUDIT_VERIFY, Permission.MODEL_READ}
    ),
    "tenant-user": frozenset(
        {Permission.INFER_WRITE, Permission.MODEL_READ, Permission.USAGE_READ}
    ),
    "readonly": frozenset({Permission.MODEL_READ}),
}


class PermissionDenied(Exception):
    """授权失败。属性带角色与权限，方便网关层原样写进审计。"""

    def __init__(self, role: str, permission: Permission) -> None:
        self.role = role
        self.permission = permission
        super().__init__(f"角色 {role} 没有 {permission.value} 权限")


def grants_for(role: str) -> FrozenSet[Permission]:
    return _GRANTS.get(role, frozenset())


def role_has(role: str, permission: Permission) -> bool:
    return permission in grants_for(role)


def require(role: str, permission: Permission) -> None:
    if not role_has(role, permission):
        raise PermissionDenied(role, permission)
