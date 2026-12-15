"""Mechanism tests for evidence scope, routing, and direct-page priority."""
from core.retrieval.evidence import (
    evidence_priority,
    query_named_document_ids,
    rank_exact_pages,
)
from core.retrieval.executor import RetrievalExecutor
from core.retrieval.planner import QueryPlanner
from core.retrieval.retriever import SearchResult

DOCS = [
    {"id": "doc-t", "title": "T536", "industry_package_id": "semiconductor"},
    {"id": "doc-a", "title": "Acme", "industry_package_id": "financial"},
    {"id": "doc-b", "title": "Beta", "industry_package_id": "financial"},
    {"id": "doc-c", "title": "Gamma", "industry_package_id": "financial"},
]


def test_query_named_documents_covers_every_named_title():
    query = "Compare T536 with Acme and Beta"
    assert query_named_document_ids(query, DOCS) == [
        "doc-t", "doc-a", "doc-b"]


def test_query_named_documents_respects_stopwords():
    docs = [{"id": "doc-x", "title": "Report"}]
    assert query_named_document_ids("show the report", docs, ["report"]) == []
    assert query_named_document_ids("show the report", docs) == ["doc-x"]


def test_route_category_uses_named_document_not_tenant_majority():
    planner = QueryPlanner.__new__(QueryPlanner)
    planner._list_retrievable_documents = lambda: DOCS
    planner._all_entity_stopwords = staticmethod(lambda: frozenset())
    assert planner._route_category("What is T536 memory?") == "semiconductor"
    assert planner._route_category("Compare Acme and Beta") == "financial"


class _FakeDB:
    def __init__(self):
        self.pages = [{"page_num": n} for n in range(1, 11)]
        self.hits = {
            "T536": list(range(1, 11)),
            "H264": [2, 5],
            "Maximum": [1, 2, 5],
            "resolution": [1, 2, 5],
        }

    def get_document_pages(self, doc_id):
        return self.pages

    def find_pages_containing(self, doc_id, term, limit=21):
        return self.hits.get(term, [])


def test_rank_exact_pages_prefers_rare_query_terms():
    db = _FakeDB()
    common = SearchResult("d", page_num=1, content="T536 Maximum resolution")
    specific = SearchResult("d", page_num=5, content="T536 H264 Maximum resolution")
    ranked = rank_exact_pages("T536 H264 Maximum resolution", [common, specific], db, "d")
    assert ranked[0].page_num == 5
    assert specific.extra_data["query_term_coverage"] > common.extra_data["query_term_coverage"]


def test_direct_evidence_priority_survives_chapter_merge():
    chapter = SearchResult("d", page_num=5, score=45.0, content="broad chapter")
    direct = SearchResult("d", page_num=5, score=20.0, content="exact page",
                          extra_data={"direct_evidence": True})
    merged = RetrievalExecutor._merge_chapter_with_fts([chapter], [direct])
    assert len(merged) == 1
    assert evidence_priority(merged[0]) == 0
    assert merged[0].content == "broad chapter"


def test_doc_scope_merges_every_step():
    planner = QueryPlanner.__new__(QueryPlanner)
    plan = {"steps": [
        {"query": "one", "doc_filter": ["old"]},
        {"query": "two", "doc_filter": []},
    ]}
    result = planner._apply_doc_scope(plan, ["new"])
    assert result["steps"][0]["doc_filter"] == ["old", "new"]
    assert result["steps"][1]["doc_filter"] == ["new"]
