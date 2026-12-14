"""Re-indexing a document must not leave its previous vector rows behind."""
import sqlite3
from types import SimpleNamespace

from core.db.tenant_db import TenantMetadataDB, TenantVectorDB
from core.ingestion.builder import DocumentIndexBuilder


def _builder(meta, vec):
    builder = DocumentIndexBuilder.__new__(DocumentIndexBuilder)
    builder._get_dbs = lambda tid: (meta, vec)
    builder._sanitize_page_text = lambda text: text
    builder._generate_page_summary = lambda text, page_num: ""
    builder._extract_entities = lambda text, plugin=None: []
    builder._extract_formulas = lambda *a, **k: []
    builder._get_page_image_for_analysis = lambda *a, **k: None
    builder._build_structure_index = lambda doc_id, page_results, parsed_doc: ({}, None)
    builder._save_structure_index_to_db = lambda *a, **k: None
    builder.layout_analyzer = SimpleNamespace(
        analyze=lambda **kw: SimpleNamespace(
            page_type="text", to_dict=lambda: {}))
    return builder


def test_rebuild_clears_old_vectors_for_the_same_doc(tmp_path):
    meta = TenantMetadataDB(tmp_path / "meta.db")
    vec = TenantVectorDB(tmp_path / "vec.db")
    meta.save_document("d1", filename="x.pdf", title="D1", status="pending_meta")
    # Old index vectors for the document being rebuilt, plus another document
    # that must not be touched.
    vec.store_l2_chunk(999, 0, "d1", [1.0, 0.0], "old", "old text")
    vec.store_l2_chunk(1000, 0, "d2", [1.0, 0.0], "other", "other text")

    page = SimpleNamespace(page_num=1, raw_text="new page text",
                           content_dict={"page_class": "TEXT"},
                           section_title="S", page_image=None)
    pre = SimpleNamespace(raw_text="new page text", ocr_results=[],
                          text_source="direct_extract", ocr_confidence=None,
                          page_image_path="")
    parsed = SimpleNamespace(pages=[page], filename="x.pdf")

    _builder(meta, vec)._build_l2("d1", parsed, [pre], "t1", None)

    conn = sqlite3.connect(vec.vec_db_path)
    doc_ids = {row[0] for row in conn.execute("SELECT doc_id FROM l2_chunks")}
    conn.close()
    assert "d1" not in doc_ids, "stale vectors from the previous index survived a rebuild"
    assert "d2" in doc_ids, "another document's vectors were removed"
