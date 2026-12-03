"""Regression tests for two P0 silent ingest failures.

P0-1: OCR required but unavailable (or failing at runtime) used to leave the
      document looking fully ingested: zero text stored, status ``verified``.
      The failure must reach the content warning channel and degrade the
      document.

P0-2: A preliminary ``pending_meta`` row was written before ``build_index``.
      When indexing failed, its file_hash stayed in the dedup lookup, so the
      retry of the same file was reported as ``already_imported`` and the API
      deleted the new upload. The row must be rolled back and dedup must only
      match retrieval-ready (``verified`` / ``degraded``) documents.
"""
import threading

import pytest
from PIL import Image

from core.config import settings
from core.db.tenant_db import TenantMetadataDB
from core.ingestion.builder import DocumentIndexBuilder
from core.ingestion.parser import ParsedDocument, ParsedPage
from core.ingestion.preprocessing import ocr_engine as oe


class _StaticParser:
    def __init__(self, doc):
        self.doc = doc

    def parse(self, path):
        return self.doc


def _make_builder(monkeypatch, db, parsed_doc):
    builder = DocumentIndexBuilder.__new__(DocumentIndexBuilder)
    builder._ingest_locks = {}
    builder._ingest_locks_guard = threading.Lock()
    builder.parser = _StaticParser(parsed_doc)
    monkeypatch.setattr(builder, "_get_dbs", lambda tid=None: (db, None))
    return builder


def _scanned_doc(tmp_path):
    doc = ParsedDocument()
    doc.filename = "scan.pdf"
    doc.original_path = str(tmp_path / "scan.pdf")
    doc.file_size = 4
    doc.pages = [ParsedPage(
        page_num=1,
        raw_text="",
        content_dict={"page_class": "TEXT"},
        page_image=Image.new("RGB", (40, 40), "white"),
    )]
    return doc


def _fake_build_index_saving_status(db):
    """Stand-in for build_index that exercises the real status/warning helpers."""
    def _build(doc_id, parsed_doc=None, preprocessed_pages=None,
               industry_hint=None, progress_callback=None, file_hash=None,
               tenant_id=None, title=None):
        warnings = DocumentIndexBuilder._collect_ingest_warnings(
            [], parsed_doc.metadata, [])
        status, metadata = DocumentIndexBuilder._ingest_warning_metadata(
            warnings, [])
        db.save_document(
            doc_id, filename=parsed_doc.filename, status=status,
            metadata=metadata, file_hash=file_hash)
        return {"doc_id": doc_id, "status": status, "warnings": warnings}
    return _build


def _run_scanned_ingest(monkeypatch, tmp_path):
    monkeypatch.setitem(settings.CHART_CONFIG, "enabled", False)
    monkeypatch.setitem(settings.OCR_CONFIG, "engine", "auto")
    monkeypatch.setattr(
        settings, "get_tenant_images_dir",
        staticmethod(lambda tenant_id: tmp_path / "images"))

    db = TenantMetadataDB(tmp_path / "metadata.db")
    doc = _scanned_doc(tmp_path)
    builder = _make_builder(monkeypatch, db, doc)
    monkeypatch.setattr(
        builder, "build_index", _fake_build_index_saving_status(db))

    source = tmp_path / "scan.pdf"
    source.write_bytes(b"scan")
    result = builder.ingest_document(
        str(source), tenant_id="tenant-a", auto_confirm=True)
    stored = db.get_document(result["doc_id"])
    return result, stored


def test_no_ocr_engine_degrades_with_content_warning(monkeypatch, tmp_path):
    monkeypatch.setattr(oe, "TESSERACT_BINARY_AVAILABLE", False)

    result, stored = _run_scanned_ingest(monkeypatch, tmp_path)

    assert result["warnings"]
    assert result["status"] != "verified"
    assert stored["status"] != "verified"
    assert stored["metadata"]["ingest_warnings"]
    assert stored["metadata"]["ingest_warning_categories"]["content"]
    assert any("OCR" in warning for warning in result["warnings"])


def test_ocr_runtime_failure_degrades_with_content_warning(monkeypatch, tmp_path):
    monkeypatch.setattr(oe, "HAS_TESSERACT", True)
    monkeypatch.setattr(oe, "TESSERACT_BINARY_AVAILABLE", True)
    monkeypatch.setattr(
        oe.OCREngine, "recognize",
        lambda self, image_path, page_num=1: (
            "", [], {"error": "tesseract crashed: boom"}))

    result, stored = _run_scanned_ingest(monkeypatch, tmp_path)

    assert result["warnings"]
    assert result["status"] != "verified"
    assert stored["status"] != "verified"
    assert any("tesseract crashed: boom" in warning
               for warning in result["warnings"])


def test_get_document_by_hash_ignores_unfinished_states(tmp_path):
    db = TenantMetadataDB(tmp_path / "metadata.db")
    for status in ("pending_meta", "failed", "processing"):
        db.save_document(
            f"{status}-doc", filename="a.pdf", status=status,
            file_hash=f"hash-{status}")
        assert db.get_document_by_hash(f"hash-{status}") is None

    db.save_document("verified-doc", filename="a.pdf", status="verified",
                     file_hash="hash-verified")
    db.save_document("degraded-doc", filename="b.pdf", status="degraded",
                     file_hash="hash-degraded")
    assert db.get_document_by_hash("hash-verified")["id"] == "verified-doc"
    assert db.get_document_by_hash("hash-degraded")["id"] == "degraded-doc"


def test_failed_build_rolls_back_hash_and_retry_succeeds(monkeypatch, tmp_path):
    doc = ParsedDocument()
    doc.filename = "retry.pdf"
    doc.original_path = str(tmp_path / "retry.pdf")
    doc.file_size = 5
    doc.pages = [ParsedPage(page_num=1, raw_text="retryable content")]

    db = TenantMetadataDB(tmp_path / "metadata.db")
    builder = _make_builder(monkeypatch, db, doc)
    attempts = {"n": 0}

    def _build(doc_id, parsed_doc=None, preprocessed_pages=None,
               industry_hint=None, progress_callback=None, file_hash=None,
               tenant_id=None, title=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("transient embedding failure")
        db.save_document(doc_id, filename=parsed_doc.filename,
                         status="verified", file_hash=file_hash)
        return {"doc_id": doc_id, "status": "verified"}

    monkeypatch.setattr(builder, "build_index", _build)

    source = tmp_path / "retry.pdf"
    source.write_bytes(b"retry")

    with pytest.raises(RuntimeError, match="transient embedding failure"):
        builder.ingest_document(
            str(source), tenant_id="tenant-a", auto_confirm=True)

    # The preliminary row (and therefore its file_hash) must be gone, not just
    # hidden from dedup: no partial document may survive the failed attempt.
    assert db.list_documents() == []

    result = builder.ingest_document(
        str(source), tenant_id="tenant-a", auto_confirm=True)

    assert attempts["n"] == 2
    assert result["status"] == "verified"
    stored = db.get_document(result["doc_id"])
    assert stored["status"] == "verified"
    assert stored["file_hash"]
