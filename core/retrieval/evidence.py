"""Domain- and language-neutral evidence selection helpers.

Vocabulary and tokenisation come from the active industry packs; this module
only applies generic evidence rules (name coverage, term coverage, and
priority ordering) so every retrieval path can share the same behaviour.
"""
import math
import re

from ..text_keywords import extract_keywords


def query_named_document_ids(text: str, docs: list[dict], stopwords=(),
                             max_docs: int = 30) -> list[str]:
    """Return documents whose title or pack token appears in ``text``.

    This is intentionally independent of any language-specific entity regex:
    document titles and pack tokenisation provide the labels, and ordinary
    substring matching checks whether they are mentioned.  A follow-up query
    that names no document can therefore inherit the previous turn's scope
    without relying on an LLM to remember it.
    """
    haystack = (text or "").casefold()
    if not haystack:
        return []
    stops = {str(s).casefold() for s in (stopwords or ()) if s}
    found: list[str] = []
    seen: set[str] = set()
    for doc in docs or []:
        doc_id = doc.get("id")
        if not doc_id or doc_id in seen:
            continue
        labels = []
        title = (doc.get("title") or "").strip()
        if title:
            labels.append(title)
            try:
                labels.extend(str(t).strip() for t in extract_keywords(title))
            except Exception:
                pass
        else:
            filename = (doc.get("filename") or "").strip()
            if filename:
                labels.append(filename.rsplit(".", 1)[0])
        matched = False
        for label in labels:
            label = label.strip().casefold()
            if len(label) < 2 or label in stops:
                continue
            if label in haystack:
                matched = True
                break
        if matched:
            seen.add(doc_id)
            found.append(doc_id)
            if len(found) >= max_docs:
                break
    return found


def _query_term_weights(query: str, metadata_db, doc_id: str,
                        total_pages: int, max_terms: int = 8) -> dict[str, float]:
    """Score pack-tokenised query terms by inverse document frequency."""
    terms = []
    seen = set()
    try:
        raw_terms = extract_keywords(query) or []
    except Exception:
        raw_terms = []
    for term in raw_terms:
        term = str(term).strip()
        key = term.casefold()
        if len(term) < 2 or key in seen:
            continue
        seen.add(key)
        terms.append(term)
        if len(terms) >= max_terms:
            break
    weights = {}
    for term in terms:
        try:
            hits = metadata_db.find_pages_containing(
                doc_id, term, limit=total_pages + 1)
        except Exception:
            hits = []
        df = len(hits)
        if 0 < df <= total_pages:
            weight = math.log((total_pages + 1) / (df + 1))
            if weight > 0:
                weights[term] = weight
    return weights


def exact_page_candidates(query: str, metadata_db, doc_id: str,
                          max_pages: int = 6, max_terms: int = 8) -> list[int]:
    """Return page numbers whose exact text covers rare query terms best.

    FTS can miss a clean pinmux/specification table whose tokens are spaced by
    the extractor while a dense ball-map page matches common terms.  Expanding
    candidates from the same pack tokenizer and IDF weights keeps the mechanism
    language- and domain-neutral.
    """
    try:
        pages = metadata_db.get_document_pages(doc_id) or []
    except Exception:
        return []
    total_pages = max(len(pages), 1)
    weights = _query_term_weights(query, metadata_db, doc_id, total_pages, max_terms)
    if not weights:
        return []
    scores: dict[int, float] = {}
    for term, weight in weights.items():
        try:
            hits = metadata_db.find_pages_containing(
                doc_id, term, limit=total_pages + 1)
        except Exception:
            hits = []
        for page_num in hits:
            scores[page_num] = scores.get(page_num, 0.0) + weight
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return [page_num for page_num, _ in ranked[:max_pages]]


def rank_exact_pages(query: str, results: list, metadata_db, doc_id: str,
                     max_terms: int = 8) -> list:
    """Order exact-search pages by weighted coverage of query terms.

    A product name can occur on almost every page while a specification term
    such as an interface standard occurs on only a few.  Raw FTS scores reward
    repeated common terms; inverse document frequency over the selected
    document restores the discriminating terms.  Pure ranking mechanism: the
    terms themselves come from the pack-driven query tokenizer.
    """
    if not results:
        return results
    try:
        pages = metadata_db.get_document_pages(doc_id) or []
    except Exception:
        return results
    total_pages = max(len(pages), 1)
    weights = _query_term_weights(query, metadata_db, doc_id, total_pages, max_terms)
    if not weights:
        return results
    ordered_terms = []
    try:
        for term in (extract_keywords(query) or []):
            term = str(term).strip()
            if term in weights and term not in ordered_terms:
                ordered_terms.append(term)
    except Exception:
        ordered_terms = []
    phrases = [
        f"{a} {b}".casefold()
        for a, b in zip(ordered_terms, ordered_terms[1:])
        if len(a) >= 2 and len(b) >= 2
    ]
    for idx, result in enumerate(results):
        text = (result.content or "").casefold()
        normalized = re.sub(r"\s+", " ", text)
        coverage = sum(weight for term, weight in weights.items()
                       if term.casefold() in text)
        # Adjacent query terms that appear adjacent in the page are stronger
        # evidence than the same terms scattered across a large table.
        coverage += sum(
            weights.get(phrase.split(" ", 1)[0], 0.0)
            + weights.get(phrase.split(" ", 1)[1], 0.0)
            for phrase in phrases if phrase in normalized
        )
        result.extra_data = dict(result.extra_data or {})
        result.extra_data["query_term_coverage"] = round(coverage, 4)
    indexed = list(enumerate(results))
    indexed.sort(key=lambda item: (
        -item[1].extra_data.get("query_term_coverage", 0.0), item[0]))
    return [result for _, result in indexed]


def evidence_priority(result) -> int:
    """Return 0 for direct exact-search evidence, 1 for broad chapter recall."""
    extra = getattr(result, "extra_data", None)
    return 0 if isinstance(extra, dict) and extra.get("direct_evidence") else 1
