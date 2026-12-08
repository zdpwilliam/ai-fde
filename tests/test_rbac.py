import pytest

from gateway.rbac import Permission, PermissionDenied, grants_for, require, role_has


class TestGrants:
    def test_admin_has_every_permission(self):
        for perm in Permission:
            assert role_has("admin", perm), perm

    def test_auditor_can_read_and_verify_but_not_infer(self):
        assert role_has("auditor", Permission.AUDIT_READ)
        assert role_has("auditor", Permission.AUDIT_VERIFY)
        assert not role_has("auditor", Permission.INFER_WRITE)

    def test_tenant_user_cannot_read_audit(self):
        """租户能推理，但看不了审计——这是 E2 的核心边界。"""
        assert role_has("tenant-user", Permission.INFER_WRITE)
        assert not role_has("tenant-user", Permission.AUDIT_READ)
        assert not role_has("tenant-user", Permission.AUDIT_VERIFY)

    def test_readonly_only_reads_models(self):
        assert grants_for("readonly") == frozenset({Permission.MODEL_READ})

    def test_unknown_role_has_nothing(self):
        assert grants_for("ghost") == frozenset()
        assert not role_has("ghost", Permission.MODEL_READ)


class TestRequire:
    def test_passes_when_granted(self):
        require("auditor", Permission.AUDIT_VERIFY)  # 不抛即通过

    def test_raises_with_actionable_message(self):
        with pytest.raises(PermissionDenied) as exc:
            require("tenant-user", Permission.AUDIT_READ)
        # 错误信息要能直接写进审计日志，故必须含角色与权限名
        assert "tenant-user" in str(exc.value)
        assert "audit:read" in str(exc.value)
        assert exc.value.role == "tenant-user"
        assert exc.value.permission is Permission.AUDIT_READ
