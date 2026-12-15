"""
Agentic Retriever - Integrated into the core retrieval engine
Intelligent retrieval based on document chapter structure, no hardcoded keywords
"""
import json
import logging
import re
import sqlite3
import struct
from string import Template

import numpy as np

from ..config import settings
from ..db.tenant_db import get_tenant_metadata_db, get_tenant_vector_db
from ..models.client import get_model_client
from ..plugins import (
    get_generic_retrieval_prompts,
    get_generic_retrieval_rules,
    render_pack_message,
)
from .retrieval_trace import RetrievalTrace

logger = logging.getLogger(__name__)


class AgenticRetriever:
    """
    Agentic Retriever - Integrated into the OpenLAD core engine
    """

    def __init__(self, tenant_id: str, config_path: str = None, spec_facts_plan: dict = None):
        self.tenant_id = tenant_id
        # Per-request diagnostics. Instance state is safe here because the engine
        # constructs this object once per query (engine._execute_agentic) and
        # releases it afterwards; unlike the executor it is NOT a tenant-cached
        # component shared by concurrent requests. Always read it through the
        # `trace` property, which materialises the collector on first use.
        self._trace = RetrievalTrace()
        # Planner output threaded from the engine so per-document spec-fact
        # lookups resolve the same industry pack terms as other retrieval paths.
        self.spec_facts_plan = spec_facts_plan or {}
        self.model_client = get_model_client()
        self.metadata_db = get_tenant_metadata_db(tenant_id)

        # Load configuration
        self.config = self._load_config(config_path)

        # The vector index is searched through the vector store. Loading every
        # chunk into Python is only a fallback when the SQLite vector extension
        # is unavailable, so a large tenant does not pay an O(N) memory copy on
        # every request.
        self.vec_index = []

        # Build catalog
        self.catalog = self._build_catalog()

    @staticmethod
    def _render_pack_prompt(prompt_key: str, **values) -> str:
        """Render a prompt template owned by the generic retrieval pack."""
        template = get_generic_retrieval_prompts().get(prompt_key, "")
        if not isinstance(template, str) or not template:
            logger.warning(f"[AGENTIC] missing generic pack prompt: {prompt_key}")
            return ""
        return Template(template).safe_substitute(**values)

    @property
    def trace(self) -> RetrievalTrace:
        """Per-request retrieval diagnostics.

        Materialised lazily: ``__init__`` is deliberately bypassed by the
        contract tests (it loads the tenant's whole vector index and catalog),
        and an instance built that way must still run the search path.
        Diagnostics must never be the reason retrieval fails.
        """
        collector = self.__dict__.get("_trace")
        if collector is None:
            collector = RetrievalTrace()
            self.__dict__["_trace"] = collector
        return collector

    def _load_config(self, config_path: str = None) -> dict:
        """Load configuration file, no defaults"""
        import json
        import os

        if config_path and os.path.exists(config_path):
            with open(config_path) as f:
                return json.load(f)

        # Default config path (relative to project root)
        default_path = str(settings.BASE_DIR / 'config' / 'agentic_search.json')
        if os.path.exists(default_path):
            with open(default_path) as f:
                return json.load(f)

        return {}

    def _load_vec_index(self) -> list:
        """Load vector database into memory"""
        vec_db_path = str(settings.get_tenant_vec_db_path(self.tenant_id))
        conn = sqlite3.connect(vec_db_path)

        chunks = []
        cur = conn.execute("SELECT page_id, chunk_idx, doc_id, embedding, chunk_text_preview, chunk_text FROM l2_chunks")
        for r in cur.fetchall():
            page_id, chunk_idx, doc_id, emb_bytes, preview, chunk_text = r
            emb = struct.unpack(f'{len(emb_bytes)//4}f', emb_bytes)
            chunks.append({
                "page_id": page_id,
                "chunk_idx": chunk_idx,
                "doc_id": doc_id,
                "embedding": np.array(emb),
                "preview": preview,
                "chunk_text": chunk_text or ""
            })

        conn.close()
        return chunks

    def _build_catalog(self) -> dict:
        """Build a compact collection catalog"""
        catalog = {"documents": []}

        with self.metadata_db.get_connection() as conn:
            docs = conn.execute(
                "SELECT id, title FROM documents "
                "WHERE status IN ('verified', 'degraded')"
            ).fetchall()
            if not docs:
                docs = conn.execute(
                    "SELECT id, title FROM documents WHERE status = 'completed'"
                ).fetchall()

            for doc in docs:
                doc_info = {
                    "doc_id": doc["id"],
                    "title": doc["title"],
                    "chapters": []
                }

                # Read all chapters first: a SQL LIMIT here keeps only the
                # earliest N chapters, so priority chapters (Features/Overview)
                # in a long document were discarded before they could be
                # selected. The catalog budget/caps below bound the result.
                chapters = conn.execute(
                    "SELECT section_title, start_page, end_page "
                    "FROM doc_structure_index WHERE doc_id = ? "
                    "ORDER BY start_page",
                    (doc["id"],)
                ).fetchall()

                # Prioritize key chapters using pack-owned terms; config values
                # remain an optional extension for deployments.
                key_terms = list(
                    get_generic_retrieval_rules().get('agentic_catalog_key_terms', []) or []
                )
                key_terms.extend(settings.AGENTIC_CONFIG.get('catalog_key_terms', []) or [])
                key_terms = [str(t).lower() for t in key_terms if str(t).strip()]

                priority_chapters = []
                other_chapters = []
                for ch in chapters:
                    title_lower = (ch["section_title"] or "").lower()
                    if any(term in title_lower for term in key_terms):
                        priority_chapters.append(ch)
                    else:
                        other_chapters.append(ch)

                # Keep priority chapters + others, with the configured total
                # cap applied after the per-group caps.
                cfg = settings.AGENTIC_CONFIG
                priority_max = cfg.get('catalog_priority_chapters_max', 20)
                other_max = cfg.get('catalog_other_chapters_max', 10)
                total_max = cfg.get('catalog_total_chapters_max', 30)
                total_max = min(total_max, cfg.get('catalog_chapter_limit', 40))
                selected = (priority_chapters[:priority_max]
                            + other_chapters[:other_max])[:total_max]
                selected.sort(key=lambda x: x["start_page"])

                for ch in selected:
                    doc_info["chapters"].append({
                        "title": ch["section_title"],
                        "pages": f"{ch['start_page']}-{ch['end_page']}"
                    })

                catalog["documents"].append(doc_info)

        return catalog

    def _get_document_structure(self, doc_title: str) -> list:
        """Get the chapter structure of a document"""
        # Find from catalog
        for doc in self.catalog.get("documents", []):
            if doc["title"] == doc_title or doc_title in doc["title"]:
                return [ch["title"] for ch in doc.get("chapters", [])]

        # If not in catalog, query from database
        with self.metadata_db.get_connection() as conn:
            # Find doc_id
            doc = conn.execute(
                "SELECT id FROM documents WHERE title LIKE ?",
                (f"%{doc_title}%",)
            ).fetchone()

            if not doc:
                return []

            # Get chapter structure
            rows = conn.execute(
                "SELECT section_title FROM doc_structure_index "
                "WHERE doc_id = ? ORDER BY start_page",
                (doc["id"],)
            ).fetchall()

            return [r["section_title"] for r in rows if r["section_title"]]

    def _expand_keywords(self, query: str, doc_title: str = "") -> list:
        """
        Have the model generate expanded keywords based on document chapter structure.
        No hardcoding; keywords must come from actual document chapters.
        """
        # First get the document's chapter structure
        chapters = self._get_document_structure(doc_title)

        if not chapters:
            # If structure unavailable, fall back to original query terms
            return [query]

        prompt = self._render_pack_prompt(
            "agentic_expand_keywords",
            query=query,
            doc_title=doc_title,
            chapters=json.dumps(
                chapters[:settings.AGENTIC_CONFIG.get('expand_chapters_max', 20)],
                ensure_ascii=False,
            ),
        )

        data = self.model_client.generate_json(prompt, max_tokens=1024, temperature=0)

        keywords = data.get("keywords", []) if data else []
        # Cap at configured max
        kw_max = settings.AGENTIC_CONFIG.get('expand_keywords_max', 5)
        keywords = keywords[:kw_max]
        self.trace.record("keywords", doc=doc_title, expanded=keywords,
                          source="llm" if data else "model_returned_nothing")
        return keywords

    def _fts_search(self, query: str, doc_id: str = None, top_k: int = 10, keywords: list = None) -> list:
        """FTS search - using model-generated keywords"""
        results = []

        # If no keywords provided, extract from query
        if not keywords:
            keywords = []
            for token in query.split():
                token = token.strip()
                if len(token) >= 3:
                    keywords.append(token)

        if not keywords:
            return results

        # Build FTS query - ensure keyword safety
        safe_keywords = []
        for kw in keywords:
            # Remove FTS special characters and parenthesized content
            kw = kw.replace('"', '').replace("'", "")
            # Remove parentheses and their content (e.g., "Video Codec (Neural Process Unit)" -> "Video Codec")
            kw = re.sub(r'\s*\([^)]*\)', '', kw)
            # Keep only first N words to avoid excessive length
            word_limit = settings.AGENTIC_CONFIG.get('fts_keyword_word_limit', 3)
            words = kw.split()[:word_limit]
            kw = ' '.join(words)
            min_len = settings.AGENTIC_CONFIG.get('fts_min_keyword_length', 2)
            if len(kw) >= min_len:
                safe_keywords.append(kw)

        # Deduplicate
        safe_keywords = list(dict.fromkeys(safe_keywords))

        if not safe_keywords:
            return results

        # Join with OR, wrap each keyword in quotes
        fts_max_kw = settings.AGENTIC_CONFIG.get('fts_max_keywords', 10)
        fts_query = ' OR '.join(f'"{kw}"' for kw in safe_keywords[:fts_max_kw])  # Max keywords

        with self.metadata_db.get_connection() as conn:
            if doc_id:
                rows = conn.execute(
                    "SELECT dp.id as page_id, dp.page_num, dp.section_title, dp.raw_text, "
                    "fts.rank as rank_score "
                    "FROM doc_pages_fts fts "
                    "JOIN doc_pages dp ON fts.rowid = dp.id "
                    "WHERE fts.doc_pages_fts MATCH ? AND dp.doc_id = ? "
                    "ORDER BY fts.rank LIMIT ?",
                    (fts_query, doc_id, top_k)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT dp.id as page_id, dp.page_num, dp.section_title, dp.raw_text, "
                    "fts.rank as rank_score "
                    "FROM doc_pages_fts fts "
                    "JOIN doc_pages dp ON fts.rowid = dp.id "
                    "WHERE fts.doc_pages_fts MATCH ? "
                    "ORDER BY fts.rank LIMIT ?",
                    (fts_query, top_k)
                ).fetchall()

            for r in rows:
                results.append({
                    'page_id': r['page_id'],
                    'page_num': r['page_num'],
                    'section_title': r['section_title'] or '',
                    'score': -r['rank_score'] if r['rank_score'] else 1.0,
                    'source': 'fts'
                })

        self.trace.record(
            "fts",
            query=fts_query,
            scoped_to_doc=bool(doc_id),
            hits=[{"page": r["page_num"], "score": round(r["score"], 3)} for r in results],
        )
        return results

    def _attach_page_nums(self, results: list) -> None:
        """Resolve vector page ids to citation page numbers in one query."""
        missing = [r for r in results
                   if r.get('page_num') is None and r.get('page_id') is not None]
        if not missing:
            return
        ids = sorted({int(r['page_id']) for r in missing})
        try:
            with self.metadata_db.get_connection() as conn:
                placeholders = ','.join('?' * len(ids))
                rows = conn.execute(
                    f"SELECT id, page_num FROM doc_pages WHERE id IN ({placeholders})",
                    ids,
                ).fetchall()
            by_id = {row['id']: row['page_num'] for row in rows}
            for result in missing:
                result['page_num'] = by_id.get(int(result['page_id']))
        except Exception as exc:
            logger.warning(f"[AGENTIC] page-number lookup failed: {exc}")

    def _semantic_search(self, query: str, doc_id: str = None, top_k: int = 10) -> list:
        """Semantic search - returns chunks with full text.

        Prefer the SQLite vector index so a large tenant is not copied into
        Python on every request. Only when the vector extension is unavailable
        do we fall back to an in-memory scan (loaded lazily, once per instance).
        """
        query_emb = np.array(self.model_client.embed(query))
        scored: list[tuple[float, dict]] = []
        try:
            vec_db = get_tenant_vector_db(self.tenant_id)
            rows = vec_db.search_l2_chunks(
                query_emb.tolist(),
                limit=top_k,
                doc_id_filter={doc_id} if doc_id else None,
                min_score=0.0,
            )
            if rows:
                conn = sqlite3.connect(vec_db.vec_db_path)
                try:
                    for row in rows:
                        pid = row["page_id"]
                        did = row["doc_id"]
                        rec = conn.execute(
                            "SELECT chunk_idx, chunk_text_preview, chunk_text "
                            "FROM l2_chunks WHERE page_id = ? AND doc_id = ? "
                            "ORDER BY chunk_idx LIMIT 1",
                            (pid, did),
                        ).fetchone()
                        if not rec:
                            continue
                        scored.append((float(row["score"]), {
                            "page_id": pid,
                            "chunk_idx": rec[0],
                            "doc_id": did,
                            "embedding": query_emb,
                            "preview": rec[1] or "",
                            "chunk_text": rec[2] or "",
                        }))
                finally:
                    conn.close()
        except Exception as exc:
            logger.warning(f"[AGENTIC] vector-store search failed, using fallback: {exc}")

        if not scored:
            if not self.vec_index:
                self.vec_index = self._load_vec_index()
            for chunk in self.vec_index:
                if doc_id and chunk["doc_id"] != doc_id:
                    continue
                norm = np.linalg.norm(query_emb) * np.linalg.norm(chunk["embedding"])
                score = float(np.dot(query_emb, chunk["embedding"]) / norm) if norm else 0.0
                scored.append((score, chunk))

        scored.sort(key=lambda x: x[0], reverse=True)
        top = scored[:top_k]
        self._attach_page_nums([chunk for _score, chunk in top])
        self.trace.record(
            "vector",
            scoped_to_doc=bool(doc_id),
            hits=[{"page": c.get("page_num"), "score": round(s, 4)} for s, c in top],
        )
        return top

    def _hybrid_search(self, query: str, doc_id: str = None, top_k: int = 10,
                       strategy: dict = None, keywords: list = None) -> list:
        """
        Hybrid search - strategy passed in externally
        """
        strategy = strategy or {}

        # Get strategy parameters (no hardcoded defaults beyond these fallback values)
        cfg = settings.AGENTIC_CONFIG
        fts_first = strategy.get('fts_first', True)
        fts_threshold = strategy.get('fts_threshold', cfg.get('fts_threshold', 5.0))
        min_fts_results = strategy.get('min_fts_results', cfg.get('fts_min_results', 2))
        vector_fallback = strategy.get('vector_fallback', True)

        # 1. FTS search
        fts_results = self._fts_search(query, doc_id, top_k=top_k, keywords=keywords)

        # 2. Check if FTS results are good enough
        has_exact = any(r.get('score', 0) > fts_threshold for r in fts_results)

        if fts_first and has_exact and len(fts_results) >= min_fts_results:
            self.trace.record(
                "merge",
                branch="fts_first",
                has_exact=has_exact,
                fts_count=len(fts_results),
                topk=[{"page": r.get("page_num"), "source": r.get("source"),
                       "score": r.get("score")} for r in fts_results],
            )
            return fts_results

        # 3. Supplement with vector search
        if vector_fallback:
            vec_results = self._semantic_search(query, doc_id, top_k=top_k)

            # Merge by page, not by chunk: citations are page-level. Keep the
            # strongest vector chunk as supplementary text without duplicating
            # an FTS hit for the same page.
            combined = {r['page_id']: dict(r) for r in fts_results}
            for score, chunk in vec_results:
                page_id = chunk['page_id']
                chunk_idx = chunk.get('chunk_idx', 0)
                scaled_score = score * settings.AGENTIC_CONFIG.get('vector_score_scale', 10.0)
                if page_id in combined:
                    existing = combined[page_id]
                    if not existing.get('chunk_text'):
                        existing['chunk_text'] = chunk.get('chunk_text', '')
                    existing['vector_score'] = max(existing.get('vector_score', 0.0), scaled_score)
                    continue
                combined[page_id] = {
                    'page_id': page_id,
                    'page_num': chunk.get('page_num'),
                    'chunk_idx': chunk_idx,
                    'score': scaled_score,
                    'source': 'vector',
                    'chunk_text': chunk.get('chunk_text', '')
                }

            results = sorted(combined.values(), key=lambda x: x['score'], reverse=True)
            self.trace.record(
                "merge",
                branch="hybrid_merge",
                has_exact=has_exact,
                fts_count=len(fts_results),
                vector_count=len(vec_results),
                topk=[{"page": r.get("page_num"), "source": r.get("source"),
                       "score": round(r.get("score", 0.0), 3)} for r in results[:top_k]],
            )
            return results[:top_k]

        return fts_results

    def _read_pages(self, doc_id: str, page_nums: list) -> list:
        """Read specified pages"""
        pages = []

        with self.metadata_db.get_connection() as conn:
            placeholders = ','.join('?' * len(page_nums))
            rows = conn.execute(
                f"SELECT page_num, section_title, raw_text "
                f"FROM doc_pages WHERE doc_id = ? AND page_num IN ({placeholders}) "
                f"ORDER BY page_num",
                (doc_id,) + tuple(page_nums)
            ).fetchall()

            for r in rows:
                pages.append({
                    'page_num': r['page_num'],
                    'section_title': r['section_title'] or '',
                    'content': r['raw_text'] or ''
                })

        return pages


    def _doc_filename(self, doc_id: str) -> str:
        try:
            doc = self.metadata_db.get_document(doc_id)
        except Exception as exc:
            logger.warning(f"[AGENTIC] filename lookup failed for document: {exc}")
            return ''
        return (doc or {}).get('filename') or ''

    @staticmethod
    def _merge_sources(sources: list) -> list:
        """Aggregate citation pages independently of retrieval chunk identity."""
        merged = {}
        for source in sources:
            doc_id = source.get('doc_id')
            if not doc_id:
                continue
            entry = merged.setdefault(doc_id, {
                **source,
                'pages': set(),
            })
            entry['pages'].update(source.get('pages') or [])
            if not entry.get('filename') and source.get('filename'):
                entry['filename'] = source['filename']
        return [
            {**entry, 'pages': sorted(entry['pages'])}
            for entry in merged.values()
        ]

    def _query_single_document(self, query: str, doc_id: str, doc_title: str) -> dict:
        """
        Execute an independent query against a single document, as if the user asked this question in isolation.
        Returns: {"has_answer": bool, "answer": str, "pages": list, "sources": list}
        """
        # 1. Keyword expansion
        expanded_keywords = self._expand_keywords(query, doc_title)

        # 2. Hybrid search
        first_word = doc_title.strip().split()[0] if doc_title and doc_title.strip() else ""
        search_query = f"{first_word} {query}" if first_word else query
        hybrid_results = self._hybrid_search(
            search_query, doc_id=doc_id, top_k=15,
            keywords=expanded_keywords
        )

        # 3. Structure filtering + expansion
        page_filter_config = self.config.get('page_filtering', {})
        skip_keywords = page_filter_config.get('skip_keywords', [])
        expand_pages = page_filter_config.get('expand_pages', 0)

        candidate_pages = set()
        candidate_chunks = []  # Store chunk_text from vector results
        for r in hybrid_results:
            page_num = r.get('page_num', 0)
            section_title = r.get('section_title', '')
            if skip_keywords and any(kw in section_title.lower() for kw in skip_keywords):
                continue
            if page_num > 0:
                candidate_pages.add(page_num)
                if expand_pages > 0:
                    for p in range(page_num + 1, page_num + 1 + expand_pages):
                        candidate_pages.add(p)
            # Collect chunk_text from vector results for direct use
            if r.get('chunk_text'):
                candidate_chunks.append(r['chunk_text'])

        q_cfg = settings.AGENTIC_CONFIG
        candidate_pages = sorted(list(candidate_pages))[:q_cfg.get('candidate_pages_max', 10)]
        if not candidate_pages and not candidate_chunks:
            return {"has_answer": False, "answer": "", "pages": [], "sources": []}

        # 4. Read pages
        pages = self._read_pages(doc_id, candidate_pages)

        # 5. Generate answer directly (like a single query, no verification step)
        query_limit = q_cfg.get('query_page_content_limit', 2000)
        content_parts = []

        # Add page content from database
        for p in pages:
            content_parts.append(f"Page {p['page_num']} ({p['section_title']}):\n{p['content'][:query_limit]}")

        # Add chunk_text from vector search results (contains complete chunk text)
        for i, chunk_text in enumerate(candidate_chunks[:5]):  # Limit to top 5 chunks
            content_parts.append(f"[Retrieved Chunk {i+1}]:\n{chunk_text[:query_limit]}")

        # Spec-fact bypass: attach THIS document's own assertion-level facts so
        # per-document answers get symmetric coverage across entities even when
        # page-level retrieval misses the relevant section. Without this, the
        # merge step's "not mentioned" iron rule amplifies a retrieval gap into
        # an authoritative-looking "no data" for the under-retrieved entity.
        try:
            from .spec_facts import format_spec_facts, lookup_spec_facts
            facts = lookup_spec_facts(query, self.metadata_db,
                                      plan=self.spec_facts_plan,
                                      doc_id_filter={doc_id})
            if facts:
                content_parts.append(format_spec_facts(facts))
        except Exception as e:
            logger.warning(f"[AGENTIC] spec-fact lookup failed (non-fatal): {e}")

        pages_text = "\n\n".join(content_parts)

        prompt = self._render_pack_prompt(
            "agentic_extract",
            query=query,
            doc_title=doc_title,
            pages_text=pages_text,
        )

        answer = self.model_client.generate(prompt, max_tokens=2000, temperature=0)

        markers = get_generic_retrieval_rules().get("no_answer_markers", []) or []
        answer_lower = (answer or "").lower()
        has_answer = (
            len(answer) > settings.AGENTIC_CONFIG.get('answer_min_length', 100)
            and not any(str(marker).lower() in answer_lower
                        for marker in markers if str(marker).strip())
        )

        from ..ingestion.page_images import document_supports_page_images
        return {
            "has_answer": has_answer,
            "answer": answer,
            "pages": [p['page_num'] for p in pages],
            "sources": [{
                "doc_id": doc_id,
                "title": doc_title,
                "filename": self._doc_filename(doc_id),
                "has_page_image": document_supports_page_images(
                    self.metadata_db.get_document(doc_id)
                ),
                "pages": [p['page_num'] for p in pages]
            }]
        }

    def _render_catalog(self, max_chars: int) -> str:
        """Render the document catalog within a character budget.

        A raw ``json.dumps(...)[:max_chars]`` cut the listing mid-document, so
        on a large collection the tail — including documents the query named —
        never reached the model. The listing is therefore rendered compactly and
        truncated on whole-document boundaries, worst-case by dropping chapter
        detail (which only narrows page targeting) before dropping documents.
        """
        docs = (self.catalog or {}).get('documents') or []
        if not docs:
            return json.dumps({'documents': []}, ensure_ascii=False)

        def render(items):
            return json.dumps({'documents': items},
                              ensure_ascii=False, separators=(',', ':'))

        full = render(docs)
        if len(full) <= max_chars:
            return full + "\n"

        # Tier 1: every document, title + doc_id only.
        minimal = [{'doc_id': d.get('doc_id'), 'title': d.get('title')}
                   for d in docs]
        shrunken = render(minimal)
        if len(shrunken) <= max_chars:
            return shrunken + "\n(chapter detail omitted to fit the listing)\n"

        # Tier 2: as many whole documents as fit, then say so explicitly so the
        # model can widen its search instead of assuming the set is complete.
        kept = []
        for doc in minimal:
            if len(render(kept + [doc])) > max_chars:
                break
            kept.append(doc)
        omitted = len(minimal) - len(kept)
        return (render(kept)
                + f"\n({omitted} more documents are not listed here; the "
                  "listing was shortened to fit.)\n")

    def retrieve(self, query: str) -> dict:
        """
        Complete Agent workflow - main public interface.
        Returns format compatible with the existing engine.
        """
        logger.info(f"[AGENTIC] Query: {query}")

        # Step 1: Understand intent + locate documents
        query_lower = query.lower()
        mentioned_docs = []
        for doc in self.catalog.get("documents", []):
            title = doc.get("title", "")
            title_lower = title.lower()
            # Avoid ASCII-only model-number regexes: any distinctive title
            # token or the whole title named in the query identifies the doc.
            matched = len(title) >= 3 and title_lower in query_lower
            if not matched:
                matched = any(
                    len(part) >= 3 and part.lower() in query_lower
                    for part in title.split()
                )
            if matched:
                mentioned_docs.append(doc)

        # Force-include hint (wording comes from the generic pack)
        forced_selection = ""
        if mentioned_docs:
            forced_selection = self._render_pack_prompt(
                "agentic_forced_selection",
                titles=", ".join(d.get("title", "") for d in mentioned_docs),
            )

        catalog_json = self._render_catalog(
            settings.AGENTIC_CONFIG.get('catalog_json_max', 4000))

        analysis_prompt = self._render_pack_prompt(
            "agentic_librarian",
            catalog_json=catalog_json,
            query=query,
            forced_selection=forced_selection,
        )

        analysis = self.model_client.generate_json(analysis_prompt, max_tokens=2048, temperature=0)

        if not analysis:
            analysis = {"target_docs": []}

        target_docs = analysis.get('target_docs', [])

        # Force-include documents explicitly mentioned in the query
        if mentioned_docs:
            existing_ids = {d.get('doc_id') for d in target_docs}
            for doc in mentioned_docs:
                if doc.get('doc_id') not in existing_ids:
                    logger.info(f"[AGENTIC] Force-including missed document: {doc.get('title')}")
                    target_docs.append({
                        'doc_id': doc.get('doc_id'),
                        'title': doc.get('title'),
                        'reason': 'Model explicitly mentioned in query',
                        'target_pages': []
                    })

        logger.info(f"[AGENTIC] Target documents: {[d.get('title') for d in target_docs]}")

        # Step 2: Query each selected document independently. Every selected
        # document is searched: grouping generic subjects into one bucket and
        # stopping at the first answer dropped evidence from the other
        # documents in a comparison.
        all_results = []
        all_sources = []
        seen_doc_ids = set()

        for doc_info in target_docs:
            doc_id = doc_info.get("doc_id")
            if not doc_id or doc_id in seen_doc_ids:
                continue
            seen_doc_ids.add(doc_id)
            doc_title = doc_info.get("title", "Unknown")

            logger.info(f"[AGENTIC] Independent query: {doc_title}")
            result = self._query_single_document(query, doc_id, doc_title)

            if result.get("has_answer"):
                all_results.append({
                    "doc_title": doc_title,
                    "answer": result["answer"]
                })
                all_sources.extend(result.get("sources", []))
                logger.info(f"[AGENTIC] {doc_title} - answer found")
            else:
                logger.info(f"[AGENTIC] {doc_title} - no answer found")

        # Step 3: Merge results + original question → final answer
        if not all_results:
            no_result = render_pack_message('no_result', query)
            return {
                "query": query,
                "context": "",
                "sources": [],
                "total_results": 0,
                "total_chars": 0,
                "strategy": "agentic_retrieve",
                "answer": no_result
            }

        # Build merge prompt
        individual_answers = "\n\n".join([
            f"=== {r['doc_title']} ===\n{r['answer']}"
            for r in all_results
        ])

        summary_prompt = self._render_pack_prompt(
            "agentic_merge",
            query=query,
            individual_answers=individual_answers,
        )

        answer = self.model_client.generate(summary_prompt, max_tokens=settings.AGENTIC_CONFIG.get('summary_max_tokens', 4000), temperature=0)

        context = individual_answers
        sources = self._merge_sources(all_sources)

        return {
            "query": query,
            "context": context,
            "sources": sources,
            "total_results": sum(len(s.get("pages", [])) for s in sources),
            "total_chars": len(context),
            "strategy": "agentic_retrieve",
            "answer": answer,
            "retrieval_trace": self.trace.to_dict(),
        }

    def release(self):
        """Drop the per-request index.

        This instance is constructed per query and loads the tenant's entire
        vector index into memory, so keeping the reference alive until GC is the
        peak-memory cost of every deep-research request. The caller invokes this
        immediately after retrieve(), and nothing reads the index afterwards.
        """
        self.vec_index = []
        self.catalog = {}
        logger.info("[AGENTIC] Per-request index released")
