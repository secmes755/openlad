"""Failed upload processing must remove the uploaded file and report failure."""
from types import SimpleNamespace

from core.api.routes import documents as docs_route


class _Builder:
    def ingest_document(self, **kwargs):
        raise RuntimeError("parse failed")


def test_failed_upload_removes_orphan_file(tmp_path, monkeypatch):
    file_path = tmp_path / "broken.pdf"
    file_path.write_bytes(b"%PDF-broken")
    updates = []
    monkeypatch.setattr(docs_route, "_update_task",
                        lambda task_id, **kw: updates.append((task_id, kw)))

    docs_route._process_document_async_sync(
        "task-1", "t1", str(file_path), None, True, _Builder(), title="broken")

    assert not file_path.exists(), "failed ingest left an unreachable upload file"
    assert any(kw.get("status") == "failed" for _tid, kw in updates)


def test_hard_delete_reports_vector_cleanup_failure(monkeypatch):
    class DB:
        def delete_document(self, doc_id, delete_files=False):
            return True

        def log_audit(self, **kwargs):
            return True

    class Vec:
        def delete_doc_vectors(self, doc_id):
            return False

    monkeypatch.setattr(docs_route, "get_tenant_metadata_db", lambda tid: DB())
    monkeypatch.setattr("core.db.tenant_db.get_tenant_vector_db", lambda tid: Vec())
    ctx = SimpleNamespace(tenant_id="t1", user_id="u1")

    result = docs_route._hard_delete_documents(ctx, ["d1"])

    assert result["success"] is False
    assert result["vector_cleanup_failed"] == ["d1"]
    assert result["deleted"] == ["d1"]
