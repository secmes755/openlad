"""Chapter selection must resolve by index, not by the first duplicate title."""
from core.retrieval import executor as executor_mod
from core.retrieval.executor import RetrievalExecutor


class _DB:
    def get_document(self, doc_id):
        return {"title": "Test Document", "filename": "test.pdf",
                "id": doc_id}

    def get_structure_index(self, doc_id):
        return [
            {"section_title": "Details", "start_page": 1, "end_page": 1,
             "summary": "", "keywords": "", "entities": ""},
            {"section_title": "Details", "start_page": 10, "end_page": 10,
             "summary": "", "keywords": "", "entities": ""},
        ]

    def get_document_pages(self, doc_id):
        return [
            {"id": 1, "page_num": 1, "raw_text": "first segment",
             "text_source": "direct_extract"},
            {"id": 2, "page_num": 10, "raw_text": "second segment",
             "text_source": "direct_extract"},
        ]


class _Model:
    def generate_json(self, *args, **kwargs):
        return {"relevant_chapters": [1]}  # the second "Details" chapter


def test_duplicate_section_title_uses_selected_index(monkeypatch):
    monkeypatch.setattr(executor_mod, "get_model_client", lambda: _Model())
    ex = RetrievalExecutor.__new__(RetrievalExecutor)
    ex.tenant_id = "t1"
    ex.metadata_db = _DB()

    results = ex._chapter_retrieve("q", "d1", max_context_quota=1000)

    assert [r.page_num for r in results] == [10]
    assert results[0].content == "second segment"
