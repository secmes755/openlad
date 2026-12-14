"""Numeric-only queries must still reach the FTS channel.

The trigram channel deliberately excludes pure numbers from mixed queries so a
year or amount does not dilute text matching. Numeric-only queries ("2024",
"2024年", "100") have no other token, though, so excluding them left both the
trigram and bigram channels empty and the lookup silently returned nothing.
"""
from core.db.tenant_db import TenantMetadataDB


def _seed(tmp_path):
    db = TenantMetadataDB(tmp_path / "meta.db")
    db.save_document("d1", filename="report.pdf", title="2024年年度报告",
                     status="verified")
    db.save_chunk("d1", 1, 1, 0, "", "",
                  "2024年公司营业收入为100亿元，同比增长12%。")
    return db


def test_plain_integer_query_is_found(tmp_path):
    db = _seed(tmp_path)
    hits = db.search_fts_chunks("2024", limit=10)
    assert hits, "a plain year query returned nothing from chunk FTS"
    assert any("2024" in h["chunk_text"] for h in hits)


def test_year_with_chinese_suffix_is_found(tmp_path):
    db = _seed(tmp_path)
    hits = db.search_fts_chunks("2024年", limit=10)
    assert hits, "a year+y suffix query returned nothing from chunk FTS"
    assert any("2024年" in h["chunk_text"] for h in hits)


def test_amount_without_unit_is_found(tmp_path):
    db = _seed(tmp_path)
    hits = db.search_fts_chunks("100", limit=10)
    assert hits, "a bare amount query returned nothing from chunk FTS"
    assert any("100亿元" in h["chunk_text"] for h in hits)


def test_absent_numeric_query_still_returns_nothing(tmp_path):
    db = _seed(tmp_path)
    assert db.search_fts_chunks("9999", limit=10) == []


def test_mixed_numeric_text_query_still_matches(tmp_path):
    db = _seed(tmp_path)
    hits = db.search_fts_chunks("2024年 营业收入", limit=10)
    assert hits
    assert any(h["doc_id"] == "d1" for h in hits)
