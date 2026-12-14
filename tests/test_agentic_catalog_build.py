"""AgenticRetriever document catalog: status, chapter priority and caps.

The catalog is the only view the librarian LLM gets of the collection. It must
contain retrievable documents, must be able to see priority chapters beyond the
first N rows of a long document, and must obey the configured total cap.
"""
from core.config import settings
from core.db.tenant_db import TenantMetadataDB
from core.retrieval.agentic_retriever import AgenticRetriever


def _agent(db):
    agent = AgenticRetriever.__new__(AgenticRetriever)
    agent.metadata_db = db
    return agent


def _db(tmp_path):
    db = TenantMetadataDB(tmp_path / "meta.db")
    db.save_document("verified", filename="v.pdf", title="Verified report",
                     status="verified")
    db.save_document("degraded", filename="d.pdf", title="Degraded report",
                     status="degraded")
    db.save_document("pending", filename="p.pdf", title="Pending report",
                     status="pending_meta")
    return db


def test_catalog_excludes_non_retrievable_documents(tmp_path):
    db = _db(tmp_path)
    catalog = _agent(db)._build_catalog()
    ids = [d["doc_id"] for d in catalog["documents"]]
    assert "verified" in ids
    assert "degraded" in ids
    assert "pending" not in ids


def test_catalog_finds_priority_chapters_late_in_a_long_document(tmp_path):
    db = _db(tmp_path)
    for i in range(50):
        title = "Features" if i == 49 else f"Chapter {i}"
        db.save_structure_index("verified", f"s{i}", title, 1, i + 1, i + 1)

    catalog = _agent(db)._build_catalog()
    doc = next(d for d in catalog["documents"] if d["doc_id"] == "verified")
    titles = [c["title"] for c in doc["chapters"]]
    assert "Features" in titles, (
        "a priority chapter near the end of a long document was never visible")


def test_catalog_obeys_total_chapter_cap(tmp_path, monkeypatch):
    db = _db(tmp_path)
    for i in range(10):
        db.save_structure_index("verified", f"s{i}", f"Chapter {i}", 1, i + 1, i + 1)
    monkeypatch.setitem(settings.AGENTIC_CONFIG, "catalog_priority_chapters_max", 20)
    monkeypatch.setitem(settings.AGENTIC_CONFIG, "catalog_other_chapters_max", 10)
    monkeypatch.setitem(settings.AGENTIC_CONFIG, "catalog_total_chapters_max", 3)

    catalog = _agent(db)._build_catalog()
    doc = next(d for d in catalog["documents"] if d["doc_id"] == "verified")
    assert len(doc["chapters"]) == 3
