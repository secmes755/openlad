"""Security boundaries introduced by the M4 review.

Each test pins a rule that used to depend on a handler remembering to check
something, or on no one probing a field:

- model endpoint URLs may not point at link-local/metadata addresses, while
  loopback and LAN endpoints stay usable (the normal deployment)
- the auth gateway is an exact allow-list, not a URL-suffix rule
- a chat session write is scoped to its owner, like the read paths
- an oversized upload reports 413, never an opaque 500
- every response carries the baseline security headers
"""
import types

import pytest
from fastapi.testclient import TestClient

from core.api.main import app
from core.api.routes import documents as documents_mod
from core.api.routes import query as query_mod
from core.db.system_db import get_system_db
from core.services.model_config import _validate_endpoint_url
from core.tenant.auth import get_auth_manager
from core.tenant.context import TenantContext, clear_tenant_context
from core.tenant.tenant_manager import get_tenant_manager

client = TestClient(app)


# --------------------------------------------------------------------------
# Model endpoint targets
# --------------------------------------------------------------------------

def test_metadata_address_rejected():
    assert _validate_endpoint_url("http://169.254.169.254/latest/meta-data")


def test_link_local_rejected():
    assert _validate_endpoint_url("http://[fe80::1]/v1")


def test_loopback_allowed():
    assert _validate_endpoint_url("http://127.0.0.1:8080/v1") is None


def test_lan_endpoint_allowed_by_default():
    # A llama-server on another machine in the same LAN is the normal install.
    assert _validate_endpoint_url("http://192.168.1.50:8080/v1") is None


def test_public_only_mode_rejects_private(monkeypatch):
    monkeypatch.setenv("OPENLAD_MODEL_ENDPOINTS_PUBLIC_ONLY", "1")
    assert _validate_endpoint_url("http://192.168.1.50:8080/v1")
    assert _validate_endpoint_url("http://127.0.0.1:8080/v1") is None


def test_scheme_and_host_required():
    assert _validate_endpoint_url("ftp://example.com")
    assert _validate_endpoint_url("http://")


# --------------------------------------------------------------------------
# Authentication gateway
# --------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "/api/v1/documents/0f0f.json",
    "/api/v1/stats.md",
    "/api/v1/documents.txt",
])
def test_suffix_no_longer_bypasses_auth(path):
    assert client.get(path).status_code == 401


def test_static_bundle_and_shells_stay_public():
    for path in ("/", "/static/admin.html"):
        assert client.get(path).status_code == 200


# --------------------------------------------------------------------------
# Security headers
# --------------------------------------------------------------------------

def test_security_headers_on_public_page():
    resp = client.get("/")
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]


def test_security_headers_on_rejected_request():
    # The 401 the gateway emits must carry them too.
    resp = client.get("/api/v1/documents")
    assert resp.status_code == 401
    assert resp.headers["x-frame-options"] == "DENY"


# --------------------------------------------------------------------------
# Chat session writes
# --------------------------------------------------------------------------

class _FakeDB:
    def __init__(self, owned: bool):
        self.owned = owned
        self.created = []
        self.messages = []
        self.queries = []

    def get_connection(self):
        owned = self.owned

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params):
                class _Cursor:
                    def fetchone(self):
                        return ("sid",) if owned else None
                return _Cursor()

        return _Conn()

    def create_chat_session(self, session_id, **kwargs):
        self.created.append(session_id)

    def save_chat_message(self, **kwargs):
        self.messages.append(kwargs)

    def log_query(self, **kwargs):
        self.queries.append(kwargs)


def _run_persist(monkeypatch, owned: bool):
    db = _FakeDB(owned)
    monkeypatch.setattr("core.db.tenant_db.get_tenant_metadata_db", lambda _tid: db)
    ctx = TenantContext(tenant_id="t1", user_id="alice", user_role="user")
    req = types.SimpleNamespace(session_id="victim-session", query="hi", industry=None)
    query_mod._persist_query_result(ctx, req, {"answer": "ok"}, 12)
    return db


def test_write_to_foreign_session_is_redirected(monkeypatch):
    db = _run_persist(monkeypatch, owned=False)
    assert "victim-session" not in db.created
    assert all(m["session_id"] != "victim-session" for m in db.messages)
    # The audit row must say a new session was created, not that one was reused.
    assert db.queries and db.queries[0]["trace"]["auto_created"] is True


def test_write_to_owned_session_is_kept(monkeypatch):
    db = _run_persist(monkeypatch, owned=True)
    assert not db.created
    assert {m["session_id"] for m in db.messages} == {"victim-session"}
    assert db.queries[0]["trace"]["auto_created"] is False


# --------------------------------------------------------------------------
# Oversized upload
# --------------------------------------------------------------------------

def _api_key(tenant_id: str, username: str) -> str:
    db = get_system_db()
    db.init_schema()
    tm = get_tenant_manager()
    if not tm.get_tenant(tenant_id):
        tm.create_tenant(name=f"tenant {tenant_id}", description="",
                         storage_quota_mb=64, tenant_id=tenant_id)
    auth = get_auth_manager()
    existing = [u for u in auth.list_users(tenant_id) if u.username == username]
    return existing[0].api_key if existing else auth.create_user(
        tenant_id=tenant_id, username=username, role="user").api_key


def test_oversized_upload_returns_413(monkeypatch):
    key = _api_key("sectest", "sec_uploader")
    monkeypatch.setattr(documents_mod, "MAX_FILE_SIZE_BYTES", 16)
    monkeypatch.setattr(documents_mod, "MAX_FILE_SIZE_MB", 1)
    try:
        resp = client.post(
            "/api/v1/documents/upload",
            files={"file": ("big.pdf", b"x" * 1024, "application/pdf")},
            headers={"Authorization": f"Bearer {key}"},
        )
        assert resp.status_code == 413, resp.text
        body = resp.json()
        message = body.get("detail") or body.get("error") or ""
        assert "exceed" in message.lower(), body
    finally:
        clear_tenant_context()
