"""Demoting an admin must provision/reactivate the personal tenant."""
import asyncio
from types import SimpleNamespace

import pytest

from core.api.routes import admin as admin_routes


def test_demoted_admin_gets_a_personal_tenant(monkeypatch):
    created = []

    class Auth:
        def __init__(self):
            self.user = SimpleNamespace(id="u1", username="admin", tenant_id="admin")
            self.updates = {}

        def get_user(self, user_id):
            return self.user

        def update_user(self, user_id, **updates):
            self.updates = updates
            return True

    class TenantManager:
        def get_tenant(self, tenant_id):
            return None

        def create_tenant(self, **kwargs):
            created.append(kwargs)
            return SimpleNamespace(**kwargs)

    auth = Auth()
    tm = TenantManager()
    monkeypatch.setattr(admin_routes, "_require_admin", lambda: None)
    monkeypatch.setattr(admin_routes, "get_auth_manager", lambda: auth)
    monkeypatch.setattr(admin_routes, "get_tenant_manager", lambda: tm)

    result = asyncio.run(admin_routes.update_user(
        "u1", admin_routes.UpdateUserRequest(role="user")))

    assert result["success"] is True
    assert created and created[0]["tenant_id"] == "uadmin"
    assert auth.updates["role"] == "user"
    assert auth.updates["tenant_id"] == "uadmin"


def test_demoted_admin_reactivates_a_soft_deleted_tenant(monkeypatch):
    class Auth:
        user = SimpleNamespace(id="u1", username="bob", tenant_id="admin")

        def get_user(self, user_id):
            return self.user

        def update_user(self, user_id, **updates):
            return True

    class TenantManager:
        def __init__(self):
            self.reactivated = []

        def get_tenant(self, tenant_id):
            return SimpleNamespace(id=tenant_id, status="deleted")

        def reactivate_tenant(self, tenant_id):
            self.reactivated.append(tenant_id)

    tm = TenantManager()
    monkeypatch.setattr(admin_routes, "_require_admin", lambda: None)
    monkeypatch.setattr(admin_routes, "get_auth_manager", lambda: Auth())
    monkeypatch.setattr(admin_routes, "get_tenant_manager", lambda: tm)

    result = asyncio.run(admin_routes.update_user(
        "u1", admin_routes.UpdateUserRequest(role="user")))

    assert result["success"] is True
    assert tm.reactivated == ["ubob"]


def test_failed_tenant_provisioning_does_not_demote(monkeypatch):
    class Auth:
        user = SimpleNamespace(id="u1", username="admin", tenant_id="admin")

        def get_user(self, user_id):
            return self.user

        def update_user(self, user_id, **updates):
            raise AssertionError("user must not be updated after tenant failure")

    class TenantManager:
        def get_tenant(self, tenant_id):
            return None

        def create_tenant(self, **kwargs):
            raise ValueError("disk full")

    monkeypatch.setattr(admin_routes, "_require_admin", lambda: None)
    monkeypatch.setattr(admin_routes, "get_auth_manager", lambda: Auth())
    monkeypatch.setattr(admin_routes, "get_tenant_manager", lambda: TenantManager())

    with pytest.raises(admin_routes.HTTPException) as exc:
        asyncio.run(admin_routes.update_user(
            "u1", admin_routes.UpdateUserRequest(role="user")))
    assert exc.value.status_code == 400
