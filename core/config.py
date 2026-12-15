"""
OpenLAD System Configuration
Core configuration management, fully standalone, uses OPENLAD_ prefix for environment variables
"""
import os
import re
from pathlib import Path

BASE_DIR = Path(__file__).parent.parent
_env_data_dir = os.environ.get("OPENLAD_DATA_DIR")
DATA_DIR = Path(_env_data_dir) if _env_data_dir else BASE_DIR / "data"

# Tenant ids come from URL path parameters and are used to build filesystem paths
# (and to rmtree on hard delete). Only this shape is accepted: no separators, no
# "..", no absolute paths, no whitespace. The first character must be
# alphanumeric so an id cannot be a hidden directory (".hidden") or stand alone
# as a path component ("..", "."). Existing ids (admin, benchmark, u_t3a,
# UUIDs) all match it.
_TENANT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

# An ordinary user's tenant id is built by prefixing the account name, so the
# name's length budget is the tenant id's minus the prefix. Deriving it keeps
# the two in step: a name that passes here always yields a legal tenant id.
# (The earlier hand-written 64 was one too many — ``u{64 chars}`` is 65, so the
# account was created while its tenant could never be.)
USER_TENANT_PREFIX = "u"
_USERNAME_MAX_LEN = 64 - len(USER_TENANT_PREFIX)

# Usernames become part of a tenant id (``u{username}``), so they are held to the
# same shape — a username that passes here always yields a valid tenant id. The
# rule is ASCII on purpose: usernames are used in URLs, database keys and
# filesystem paths, and non-ASCII input has no defined normalisation there. The
# first character must be alphanumeric so a name like ".." or ".hidden" cannot
# appear as a path component on its own.
_USERNAME_RE = re.compile(rf"[A-Za-z0-9][A-Za-z0-9_.-]{{0,{_USERNAME_MAX_LEN - 1}}}")
USERNAME_RULE = (f"1-{_USERNAME_MAX_LEN} characters, must start with a letter or "
                 "digit, then letters/digits/underscore/dot/hyphen only")


def user_tenant_id(username: str) -> str:
    """Return the tenant id an ordinary (non-admin) account is provisioned under.

    Single definition of the ``u{username}`` convention: the name is validated
    first and the result is asserted to be a legal tenant id, so no caller can
    build an id that ``get_tenant_data_dir`` would later refuse.
    """
    validate_username(username)
    tid = f"{USER_TENANT_PREFIX}{username}"
    if not _TENANT_ID_RE.fullmatch(tid):
        # Only reachable if the two rules above drift apart; fail loudly here
        # rather than half-creating an account whose tenant can never exist.
        raise ValueError(
            f"internal error: username {username!r} yields illegal tenant id "
            f"{tid!r}; the name and tenant-id length budgets are out of sync"
        )
    return tid


def validate_username(username: str) -> str:
    """Return ``username`` if it is a legal account name, else raise ValueError.

    Enforced at the account-creation entry point so an illegal name is refused
    with a clear message, rather than surfacing later as a filesystem error when
    ``u{username}`` is turned into a tenant directory.
    """
    if not isinstance(username, str) or not _USERNAME_RE.fullmatch(username):
        raise ValueError(f"invalid username {username!r}: must be {USERNAME_RULE}")
    return username

# Global system data
SYSTEM_DB_PATH = DATA_DIR / "system.db"
TENANTS_DIR = DATA_DIR / "tenants"

# Common subdirectories
LOG_DIR = BASE_DIR / "logs"
UPLOAD_DIR = DATA_DIR / "uploads"

# Industry pack directory
INDUSTRIES_DIR = BASE_DIR / "industries"

# Frontend static assets
STATIC_DIR = BASE_DIR / "frontend" / "web" / "dist"
IMAGES_DIR = DATA_DIR / "images"


def ensure_dirs():
    for d in [LOG_DIR, DATA_DIR, TENANTS_DIR, UPLOAD_DIR, STATIC_DIR, IMAGES_DIR]:
        d.mkdir(exist_ok=True, parents=True)


# =============================================================================
# Retrieval Limits
# =============================================================================
# Retrieval result counts reach a `LIMIT ?` binding. SQLite reads a negative
# limit as "no limit at all" and a huge one as "read the whole table", so the
# value is bounded at the request model *and* clamped again at the retriever
# entry — the retriever is a public entry point and not every caller goes
# through the API model.
MAX_RESULTS_CAP = 100


# =============================================================================
# Model Service Endpoints
# =============================================================================
LLM_BASE_URL = os.environ.get("OPENLAD_LLM_URL", "http://localhost:8080/v1")
LLM_MODEL_NAME = os.environ.get("OPENLAD_LLM_MODEL", "")  # User must configure, no default
EMBEDDING_API_BASE = os.environ.get("OPENLAD_EMB_URL", "http://localhost:8081/v1")
EMBEDDING_MODEL_NAME = os.environ.get("OPENLAD_EMB_MODEL", "")  # User must configure, no default
CHART_VLM_BASE_URL = os.environ.get("OPENLAD_CHART_VLM_URL", LLM_BASE_URL)
CHART_VLM_MODEL_NAME = os.environ.get("OPENLAD_CHART_VLM_MODEL", LLM_MODEL_NAME)

# Read timeout for a single model request. A working call finishes in tens of
# seconds; the former 300s ceiling meant a stalled request held a worker for
# five minutes before the client even began retrying, and three retries could
# occupy it for fifteen. Fail fast and let the retry handler do its job.
LLM_REQUEST_TIMEOUT = int(os.environ.get("OPENLAD_LLM_TIMEOUT", "120"))
EMBEDDING_REQUEST_TIMEOUT = int(os.environ.get("OPENLAD_EMB_TIMEOUT", "120"))

# =============================================================================
# API Service Configuration
# =============================================================================
# Supports both naming conventions: OPENLAD_API_HOST/PORT (canonical) and OPENLAD_HOST/PORT (start.sh legacy)
API_HOST = os.environ.get("OPENLAD_API_HOST") or os.environ.get("OPENLAD_HOST", "0.0.0.0")
API_PORT = int(os.environ.get("OPENLAD_API_PORT") or os.environ.get("OPENLAD_PORT", "11296"))

# CORS Configuration: Default to localhost only for security. Set OPENLAD_CORS_ORIGINS env var for production.
_cors_raw = os.environ.get("OPENLAD_CORS_ORIGINS", "http://localhost:11296,http://127.0.0.1:11296")
if _cors_raw == "*":
    CORS_ORIGINS = ["*"]
else:
    CORS_ORIGINS = [o.strip() for o in _cors_raw.split(",") if o.strip()]

# =============================================================================
# Query Concurrency Policy
# =============================================================================
# External mode: concurrency controlled by env vars, no hardware probing
# mode: auto | serial (force serial) | parallel (allow concurrent)
QUERY_CONCURRENCY_MODE = os.environ.get("OPENLAD_QUERY_CONCURRENCY_MODE", "auto")
# max_concurrent: 0=use default policy, >0=force explicit
QUERY_MAX_CONCURRENT = int(os.environ.get("OPENLAD_QUERY_MAX_CONCURRENT", "0"))
# LLM concurrent slots (for OpenAI API concurrency control)
LLM_MAX_CONCURRENT = int(os.environ.get("OPENLAD_LLM_NP", "1"))

# =============================================================================
# Ingestion Concurrency Configuration
# =============================================================================
# These control how many pages / chart regions are processed concurrently during
# document ingestion.  Set them to match your LLM server's --parallel value
# (the number of simultaneous requests the LLM can handle).
#
# Default 1 is safe for all hardware.  Increase if your LLM has more slots.
# e.g. llama-server --parallel 2 → set both to 2
INGEST_MAX_WORKERS = int(os.environ.get("OPENLAD_INGEST_MAX_WORKERS", "1"))
CHART_VLM_MAX_WORKERS = int(os.environ.get("OPENLAD_CHART_VLM_MAX_WORKERS", "1"))
# Rebuild labeled ruled-grid diagrams (ball maps, register maps) as clean
# tables during ingestion (deterministic, model-free). 1=on, 0=off.
GRID_RECONSTRUCTION_ENABLED = int(os.environ.get("OPENLAD_GRID_RECONSTRUCTION_ENABLED", "1"))
# Fold spaces between consecutive single CJK characters (e.g. pdfplumber
# emitting "瑞 芯 微" for "瑞芯微") back together at ingestion time.
# Only runs of 3+ spaced CJK chars are touched, so table cells like
# "是 否" (two adjacent single chars) are preserved. Disable with 0 to
# store extracted text verbatim.
CJK_SPACE_NORMALIZATION_ENABLED = int(os.environ.get("OPENLAD_CJK_SPACE_NORMALIZATION_ENABLED", "1"))
# Scope retrieval candidates to the report epoch the user explicitly named
# (e.g. "<year> annual report" keeps only documents of that epoch). A bare
# comparison period does NOT name a document — comparative columns live inside
# the named report. Documents with no parseable epoch are never
# pruned, and pruning that would empty the candidate set is refused.
# Disable with 0 to restore pre-scoping behaviour.
REPORT_EPOCH_SCOPING_ENABLED = int(os.environ.get("OPENLAD_REPORT_EPOCH_SCOPING_ENABLED", "1"))
# Harvest per-section identifier inventory (e.g. UART0-UART9) into the
# structure index so chapter selection can match instance-level queries.
SECTION_ENTITY_HARVEST_ENABLED = int(os.environ.get("OPENLAD_SECTION_ENTITY_HARVEST_ENABLED", "1"))
# Minimum classifier confidence before an INFERRED document category may
# select the industry pack used for spec-fact extraction. Below it the document
# gets no pack specialisation (conservative: guessing the vocabulary is worse
# than not using one). An industry explicitly declared on upload is unaffected.
CLASSIFICATION_CONFIDENCE_FLOOR = float(
    os.environ.get("OPENLAD_CLASSIFICATION_CONFIDENCE_FLOOR", "0.5"))

# =============================================================================
# Context Window Configuration
# =============================================================================
def _compute_synthesis_budgets(llm_max_tokens: int) -> tuple[int, int, int]:
    """Derive prompt/evidence budgets from the deployed per-slot window.

    Prompt, evidence and reserved output share one context window. Hard-coding
    the character limits for one deployment silently threw away extra capacity
    when a larger-context model was served. The prompt-overhead allowance stays
    bounded, while the evidence budget grows with the window.
    """
    output_tokens = 4096
    ratio = 0.7
    protocol_reserve = 512
    overhead_allowance = 10000
    safe_chars = max(
        0,
        int((max(1, llm_max_tokens) - output_tokens) * ratio) - protocol_reserve,
    )
    overhead = min(overhead_allowance, max(0, safe_chars - 1000))
    evidence_budget = max(0, safe_chars - overhead)
    return safe_chars, overhead, evidence_budget


_llm_max_tokens = int(os.getenv("OPENLAD_LLM_MAX_TOKENS", "32768"))
_synthesis_safe_chars, _synthesis_prompt_overhead_chars, _synthesis_context_budget = (
    _compute_synthesis_budgets(_llm_max_tokens)
)

CONTEXT_CONFIG = {
    "llm_max_tokens": _llm_max_tokens,  # Per-slot context window
    "token_to_char_ratio": 0.7,
    "phase1_coarse_topk": 100,
    "phase2_max_chars": 60000,
    # Maximum context chars for exhaustive scan queries (e.g. "which crimes carry the death penalty?")
    # Must be large enough to hold the full document to avoid truncating the latter half and missing content
    "avg_page_chars": 1200,
    "min_pages_per_doc": 5,
    "max_pages_per_doc": 80,
    "filtered_steps_quota_ratio": 0.8,
    # ── Synthesis context budget (prompt + output share one window) ──
    # Chat protocol bytes are small but must not be spent on document content.
    "prompt_protocol_reserve_chars": 512,
    # Maximum prompt chars after reserving synthesis_max_tokens for the answer:
    # int((llm_max_tokens - 4096) * 0.7) - 512.
    "synthesis_safe_chars": _synthesis_safe_chars,
    # Normal prompt overhead (system instruction, pack rules, question, labels).
    # The synthesizer also measures the actual prompt and shrinks the context if
    # a pack exceeds this estimate; this is a retrieval budget, not a guarantee.
    "synthesis_prompt_overhead_chars": _synthesis_prompt_overhead_chars,
    # Evidence budget fills the remainder of the safe prompt window after the
    # bounded overhead allowance, so larger deployed windows are usable.
    "synthesis_context_budget": _synthesis_context_budget,
    # Map-Reduce trigger: context exceeding this goes through chunked extraction
    # DISABLED: Map-Reduce causes 3-4x latency increase with minimal quality gain.
    # Context is truncated instead, which preserves the most relevant leading content.
    "map_reduce_threshold": 999999,  # Effectively disabled
    # Map phase: per-chunk size (duplicate of the one below; kept disabled
    # together with Map-Reduce — the effective value is defined in the
    # context-extraction section)
    # Max Map chunks (caps LLM calls = caps latency)
    "map_reduce_max_chunks": 5,
    # Reduce phase: input limit per Reduce call
    "map_reduce_reduce_limit": 15000,  # 65536 × 0.7 × 0.33
    # ── Retrieval executor hardcoded values (moved from executor.py) ──
    # Structured extraction: sampling size for uniform sampling (start/middle/end)
    # Structured extraction: LLM max_tokens for data extraction
    # Chapter retrieval: max chapters LLM can select
    "chapter_select_max": 20,
    # Chapter retrieval: LLM max_tokens for chapter selection
    "chapter_select_max_tokens": 1024,
    # Chapter retrieval: pin pages containing selective exact query-term hits
    # above the character-budget cut, so blind tail truncation can never drop
    # the only page that literally mentions the queried parameter.
    # Set False to roll back to pure document-order truncation.
    "chapter_exact_match_pinning": True,
    # Industry-pack query-term expansion: append the pack's declared term synonyms
    # (retrieval/rules.yaml -> spec_query_terms) to the FTS keywords when the query
    # names the declared term, so a question written in everyday words can reach the
    # page that states the value under the industry's own term. Set False (or
    # OPENLAD_PACK_TERM_EXPANSION=0) to roll back to the pack-independent keywords.
    "pack_term_expansion": os.environ.get(
        "OPENLAD_PACK_TERM_EXPANSION", "1").strip().lower()
    not in ("0", "false", "no", "off"),
    # Single-step query quota cap (for 128K context models)
    "single_step_quota_max": 80000,
    # Multi-step query total quota cap
    "multi_step_quota_max": 80000,
    # Max results per document for single-document queries
    "max_results_per_doc": 15,
    # Max results multiplier for multi-document queries (per_doc = max_results_per_doc × num_docs)
    "max_results_multi_doc_multiplier": 1,
    # Decomposed sub-query merge context cap (per sub-query)
    "decomposed_sub_merge_cap": 30000,
    # Extraction sampling: size of each fragment (start/middle/end/tail)
    # Extraction fallback truncation limit
    # Minimum step quota (for multi-step queries)
    "min_step_quota": 5000,
    # Minimum single-step quota (for single-step queries with large quota)
    "min_single_step_quota": 20000,
    # Chapter retrieve fallback quota (when max_context_quota not provided)
    "chapter_fallback_quota": 32000,
    # Document list limit for doc_filter resolution
    "doc_filter_list_limit": 10000,
    # ── Synthesizer hardcoded values (moved from synthesizer.py) ──
    # Standard synthesis: LLM max_tokens
    "synthesis_max_tokens": 4096,
    # Context extraction: max_chars for _extract_relevant_context
    "context_extract_max_chars": 10000,
    # Context extraction: keyword sample size
    "context_extract_keyword_sample": 3000,
    # Context extraction: deduplication window
    "context_extract_dedup_window": 1000,
    # Context extraction: start/end fragment size
    "context_extract_fragment_size": 3000,
    # Self-check context sampling: max evidence-anchor keywords per answer
    "context_extract_max_keywords": 20,
    # Answer self-check (LLM reviews its own answer against the evidence and may
    # replace it). Off by default: it costs one extra LLM round trip per answer.
    # It applies to real industry packs only — the always-on generic base carries
    # no domain rules to enforce.
    "self_check_enabled": False,
    # Map-Reduce: chunk size for splitting context
    "map_reduce_chunk_size": 8000,
    # Direct generation: max_tokens for simple queries
    "direct_generate_max_tokens": 4096,
    # ── Retriever / Merger hardcoded values (moved from retriever.py) ──
    # Merger: default max_context_chars
    "merger_default_max_chars": 32000,
    # Merger: minimum chars per document
    "merger_min_chars_per_doc": 5000,
    # Merger: minimum score threshold for results
    "merger_min_score_threshold": 0.15,
    # Merger: relative floor for score scales that sit below the absolute one.
    # Fused rank scores (~0.01-0.05) and raw FTS scores (1-1000) do not share a
    # scale, so an absolute floor alone deletes every row of the former.
    "merger_min_score_ratio": 0.35,
    # Fusion of pack synonym routes (RRF). A pack synonym is evidence, not a
    # replacement for the query, so its routes count half as much as the user's
    # own wording; the precision term keeps a single exact route from losing to
    # broad agreement across several loose routes.
    "pack_term_fusion_weight": 0.5,
    "pack_term_precision_weight": 1.0,
    # Merger: low-value page score penalty
    "merger_low_value_penalty": 3.0,
    # Merger: content length cap by score tier (top, high, medium, low, floor)
    "merger_content_cap_top": 16000,
    "merger_content_cap_high": 10000,
    "merger_content_cap_medium": 6000,
    "merger_content_cap_low": 3000,
    "merger_content_cap_floor": 3000,
    # FIX: A single high-score page (e.g. a 48K-char pin list) must not be allowed
    # to monopolize the per-document quota and starve every other relevant page.
    # Single-page content cap = max(floor, per_doc_quota * fraction). Applied on
    # top of the score-tier cap above (min of the two).
    "merger_single_page_cap_fraction": 0.25,
    # Merger: max source content returned to client
    "merger_max_source_content": 8000,
    # ── Retriever: structure-index chapter filter widening (generic) ──
    # Top-K chapters selected by IDF-weighted keyword scoring, unioned into the
    # chapter page filter. Only ever widens the filter, never narrows it.
    "structure_chapter_weighted_topk": 5,
    # Retriever: rare-token page rescue (generic). Exact identifiers (pin names,
    # register names, part numbers, codes) that are rare in the structure index
    # rescue the pages containing them verbatim from chapter-filter exclusion.
    "rare_token_rescue_enabled": True,
    # A query keyword qualifies as "rare" when it matches at most this many
    # structure-index sections (0 = no section mentions it at all).
    "rare_token_max_structure_df": 2,
    # Max rare keywords to rescue per document (bounds extra page scans).
    "rare_token_max_tokens": 5,
    # A rare keyword matching more pages than this is non-discriminating and skipped.
    # Excerpt-only delivery makes rescued pages cheap, so this can be generous.
    "rare_token_max_pages": 16,
    # Hard cap on total rescued pages per retrieval, ranked by token selectivity.
    # Prevents rescued pages from flooding the merger's context budget.
    "rare_token_max_rescued_pages": 12,
    # Score assigned to pages appended/boosted by exact rare-token matches. Keeps
    # them at the top content-cap tier and ahead of merger budget pressure.
    "rare_token_rescue_score": 45.0,
    # Direct FTS page hits accompanying chapter recall outrank ordinary chapter
    # pages (10.0), but remain below rare-identifier rescue. This prevents the
    # broad chapter context from pushing the exact evidence out of the merger.
    "chapter_direct_evidence_score": 20.0,
    # Exact-search pages pinned ahead of broad chapter recall; bounded so
    # incidental FTS hits cannot crowd out the rest of the context.
    "direct_evidence_pin_pages": 4,
    # ── Hybrid vector recall v2 (conservative) ──
    # Historical constraint: early experiments showed raw vector recall was LESS
    # accurate than FTS for exact-lookup, so vector was demoted to a fallback-only
    # path. This block must NOT replace or delete any FTS result. It only:
    #   A. boosts pages already recalled by FTS/structure when the vector signal
    #      independently confirms them (rescues low-frequency feature sentences
    #      like "Support ten UART interfaces" from ranking loss), and
    #   B. appends strongly-matching pages (strict threshold, capped per doc) that
    #      FTS missed, with a low base score so they never displace FTS leaders.
    "hybrid_vector_enabled": True,        # master switch; False = pure FTS (current behavior)
    "hybrid_vector_min_score": 0.45,      # similarity threshold (stricter than fallback 0.3)
    "hybrid_vector_per_doc": 4,           # max gap-filled pages per doc
    "hybrid_vector_boost_scale": 25.0,    # confirmed-page boost = vec_score * scale
    "hybrid_vector_supplement_base": 5.0, # base score for gap-filled pages (tail, low)
    # Exact-match excerpt: chars of context window around each keyword hit, and
    # max windows per rescued page. The excerpt is prepended to the page content
    # so critical rows survive truncation and stay salient to the LLM.
    "exact_match_window_chars": 1500,
    "exact_match_max_windows": 4,
    # ── Low-value section indicators (generic document metadata pages) ──
    # These are cross-language generic patterns for cover/TOC/copyright pages
    # Industry-specific low-value sections should be defined in industry package rules.yaml
    "low_value_section_indicators": [],
    # FIX: VLM-generated page descriptions are AI hallucination risk (e.g. a VLM
    # miscounted FCBGA636L as 560 solder balls on a package drawing). Penalize
    # these pages heavily so authoritative text pages (Features) outrank them.
    # 0 disables the penalty.
    "vlm_page_penalty": 15.0,
    # ── Spec facts bypass: assertion-level (entity, attribute, value) index ──
    # Built from authoritative page text (never VLM descriptions). Spec queries
    # ("X 的 Y 是多少") look up the index first; hits are prepended to the
    # context as authoritative evidence, bypassing page/chapter-granularity
    # retrieval weaknesses (the abstraction layer the vector-hybrid / VLM-
    # penalty / chapter-scope patches were compensating for).
    "spec_facts_enabled": True,
    "spec_facts_max_inject": 12,          # max facts prepended to context
    "spec_facts_min_hits": 2,             # min keyword hits for a fact to qualify
    "spec_facts_entity_restriction": True,  # scope injected facts to query-named entities
    # Selectivity guard for keyword matching: a keyword whose hits span more
    # distinct attributes than the threshold has no discriminating power —
    # generic verbs (e.g. "support") appear in the source line of nearly
    # every "Support X" fact and would otherwise qualify all of them,
    # flooding the injected block with irrelevant authoritative-looking rows.
    # Measured against the document's own fact table; entity-vocabulary
    # tokens are exempt (entity restriction handles them). No wordlists.
    "spec_facts_selectivity_guard": os.environ.get(
        "OPENLAD_SPEC_FACTS_SELECTIVITY_GUARD", "1") == "1",
    "spec_facts_selectivity_max_attrs": int(os.environ.get(
        "OPENLAD_SPEC_FACTS_SELECTIVITY_MAX_ATTRS", "3")),
    # Presentation of injected facts. "source_first": the verbatim source
    # sentence leads (the flattened value stays internal for matching only) —
    # an enumeration like "PCIe3.1(8Gbps), PCIe2.1" invites literal-list
    # readings by small models ("3.0 is not in the list -> unsupported").
    # "value_first": legacy attribute:value rendering. One-switch rollback.
    # Env-overridable for ops rollback without a code edit.
    "spec_facts_presentation": os.environ.get(
        "OPENLAD_SPEC_FACTS_PRESENTATION", "source_first"),
    # Evidence appendix: after the LLM answer, mechanically append the verbatim
    # source sentences behind the injected facts (never model-written). The
    # reader gets an auditable original even when the narrative layer slips.
    "spec_facts_evidence_appendix": os.environ.get(
        "OPENLAD_SPEC_FACTS_APPENDIX", "1") == "1",
    "spec_facts_evidence_max": 5,             # max excerpt lines appended
    "rewrite_collapse_guard": True,         # planner rewrite dropping a query entity -> frame synthesis with the original query
    # Query-term vocabulary is pack data. Core merges the active pack's
    # spec_query_terms during assertion lookup; an empty core table is required
    # so language or domain terminology cannot leak into unrelated tenants.
    "spec_query_terms": {},
}

# Planner configuration
PLANNER_CONFIG = {
    "doc_filter_cap": 30,
    "title_display_max": 50,
    "filename_display_max": 40,
    "display_string_max": 80,
    "estimated_chars_default": 30000,
    "estimated_chars_prompt": 50000,
    "pronoun_query_length_threshold": 15,
    "short_query_length_threshold": 10,
}

# Router configuration
ROUTER_CONFIG = {
    "deep_explore_multiplier": 15,
    "deep_explore_max_results": 500,
}

# Agentic retriever configuration
AGENTIC_CONFIG = {
    "catalog_chapter_limit": 40,
    "catalog_priority_chapters_max": 20,
    "catalog_other_chapters_max": 10,
    "catalog_total_chapters_max": 30,
    "expand_keywords_max": 5,
    "expand_chapters_max": 20,
    "fts_keyword_word_limit": 3,
    "fts_min_keyword_length": 2,
    "fts_max_keywords": 10,
    "fts_threshold": 5.0,
    "fts_min_results": 2,
    "vector_score_scale": 10.0,
    "query_page_content_limit": 2000,
    "candidate_pages_max": 10,
    "answer_min_length": 100,
    "catalog_json_max": 4000,
    "summary_max_tokens": 4000,
    # Key terms for catalog chapter prioritization come from the generic pack
    # (`agentic_catalog_key_terms`); config remains an optional extension point.
    "catalog_key_terms": [],
    # Keywords for comparison detection (language-agnostic)
}

# =============================================================================
# Embedding Configuration
# All chunk/embedding size limits derive from the embedding model's context window.
# =============================================================================
_emb_ctx = int(os.environ.get("OPENLAD_EMB_CTX_SIZE", "8192"))
_emb_char_ratio = float(os.environ.get("OPENLAD_EMB_TOKEN_CHAR_RATIO", "1.5"))
_emb_safety = float(os.environ.get("OPENLAD_EMB_SAFETY_RATIO", "0.7"))
# llama-server physical batch: max tokens a single input may contain.
# Must match the deployed llama-server --batch-size — a single input larger
# than this is rejected outright ("input (N tokens) is too large to process")
# and the chunk is silently skipped. Default 2048 matches llama.cpp's own
# default --batch-size, so an undeclared deployment behaves exactly as before.
_emb_max_input_tokens = int(os.environ.get("OPENLAD_EMB_MAX_INPUT_TOKENS", "2048"))

EMBEDDING_CONFIG = {
    # Embedding model context window (must match llama-server -c value)
    # Conservative token→char ratio (1.5 for mixed CN/EN, 4.0 for pure EN)
    "token_to_char_ratio": _emb_char_ratio,
    # Safety margin: only use this fraction of the context window
    # Hard cap: any single chunk exceeding this will be split (derived).
    # Bound by both the context window and the physical batch: whichever is
    # tighter wins, so chunks stay embeddable on small-batch deployments.
    "max_chunk_chars": int(min(
        _emb_ctx * _emb_char_ratio * _emb_safety,
        _emb_max_input_tokens * _emb_char_ratio * _emb_safety,
    )),
    # Target chunk size for retrieval granularity (smaller = more precise)
    "chunk_size": int(os.environ.get("OPENLAD_EMB_CHUNK_SIZE", "1600")),
    # Per-document chunk count safety cap
    "max_chunks_per_doc": int(os.environ.get("OPENLAD_EMB_MAX_CHUNKS_PER_DOC", "5000")),
    # Batch size for embedding API calls (more = faster but more memory on server)
    "batch_size": int(os.environ.get("OPENLAD_EMB_BATCH_SIZE", "8")),
    # Single-embed / batch truncation limit, likewise bounded by the
    # physical batch (chars = tokens × ratio × safety).
    "max_embed_chars": int(min(
        _emb_ctx * _emb_char_ratio * _emb_safety * 0.8,
        _emb_max_input_tokens * _emb_char_ratio * _emb_safety,
    )),
    # Declared physical batch (tokens per single input) — for logs/asserts
    "max_input_tokens": _emb_max_input_tokens,
}

# =============================================================================
# OCR Configuration
# =============================================================================
OCR_CONFIG = {
    "engine": os.environ.get("OPENLAD_OCR_ENGINE", "auto"),
    "language": "zh_en",
    "min_confidence": 0.6,
    "enable_deskew": True,
    "fallback_engine": "vlm",
}

# =============================================================================
# Layout Analysis Configuration
# =============================================================================
LAYOUT_CONFIG = {
    "model": "pp_doclayout_v3",
    "detect_columns": True,
    "restore_reading_order": True,
    "element_types": [
        "text", "title", "section-header", "caption", "footnote",
        "page-header", "page-footer", "picture", "table", "formula", "list-item"
    ],
}

# =============================================================================
# Formula Recognition Configuration
# =============================================================================
FORMULA_CONFIG = {
    "model": "pix2tex",
    "output_format": "latex",
    "keep_image": True,
    "min_confidence": 0.7,
}

# =============================================================================
# Chart / Semantic-Vision Analysis Configuration
# =============================================================================
# Semantic vision enrichment (chart-region description, PDF-page VLM
# analysis, image description) and VLM page classification run on the MAIN LLM
# and therefore require a vision-capable main LLM (mmproj loaded). The reference
# deployment has a text-only main LLM and a dedicated OCR endpoint for
# transcription, so these semantic features are OFF by default. Deployments whose
# main LLM carries vision enable them explicitly:
#   OPENLAD_CHART_ANALYSIS=1        chart-region semantic description
#   OPENLAD_IMAGE_DESCRIPTION=1     PDF-page image description (non-OCR mode)
# Accepts 1/on/true (enable) or 0/off/false/no/empty (disable).
CHART_CONFIG = {
    # Chart-region semantic description master switch (builder gates on it).
    "enabled": os.environ.get("OPENLAD_CHART_ANALYSIS", "0").strip().lower()
               in ("1", "on", "true"),
    "min_region_area": 15000,
    "max_regions_per_page": 4,
    "min_region_wh": 120,
    "text_dilate_size": 25,
    "margin_ignore": 15,
    "vlm_max_tokens": 1024,
    "vlm_temperature": 0.2,
    "max_image_size": 1024,
    "append_to_raw_text": True,
    # Page classification / image description guards
    "vlm_min_text_len_for_candidate": 1000,  # pages with more text are not VLM candidates
    # Text length alone is a poor test for tables. A page of a table can carry
    # plenty of characters and still lose the column alignment on plain
    # extraction: "<row label> <n1> <n2> <n3> ..." names no column, so the
    # values cannot be attributed to a row.
    # Such rows trip this detector and reach the vision model regardless of how
    # much text the page holds. A row counts when it starts with a text label
    # and continues with >= 4 numeric cells - the shape of a flattened data row.
    #
    # OFF by default. It fixes the pages it targets (a transcribed table keeps
    # its headers) but every such page gains a second copy of its content, the
    # index grows, and the synthesis budget then truncates pages that used to
    # answer questions. Turn on once retrieval has room for the extra content,
    # or when a specific document is known to need it.
    "table_to_vision_enabled": os.environ.get("OPENLAD_TABLE_VISION", "0").strip().lower()
                               in ("1", "on", "true"),
    "table_row_min_numeric_cells": 4,
    "table_min_wide_rows_for_candidate": 3,
    "vlm_image_description_enabled": os.environ.get("OPENLAD_IMAGE_DESCRIPTION", "0").strip().lower()
                                     in ("1", "on", "true"),
    "vlm_image_description_max_tokens": 1024,
    "vlm_image_description_temperature": 0.2,
    # Dedicated OCR endpoint transcription (used when model_config ocr_url is
    # set): visual candidate pages are transcribed directly instead of the
    # VLM classify -> CHART/IMAGE split.
    # Max tokens for OCR page transcription. OvisOCR2 (0.8B) official
    # inference uses max_tokens=16384; short budgets force the model into
    # over-generation once the real content is exhausted, so keep parity
    # with the reference config (llama-server ctx must be >= this value).
    "ocr_transcription_max_tokens": 16384,
    "ocr_transcription_temperature": 0.0,
    # Continuation rounds when a page transcription hits the token budget
    # (finish_reason == "length"): the page image is resent with a resume
    # cue and the output appended, so a dense page is no longer shipped
    # truncated. 0 restores the old detect-and-warn-only behaviour.
    "ocr_transcription_max_continuations": int(os.environ.get("OPENLAD_OCR_MAX_CONTINUATIONS", "2")),
}

# =============================================================================
# PDF Watermark Removal Configuration (ingestion pre-pass)
# =============================================================================
# Rotated, page-repeated text on the PDF text layer (watermarks) is interleaved
# inside body words by line-based extraction, which silently breaks word tokens
# and with them the exact-match retrieval channel. Cleaning the PDF itself
# before extraction covers text, tables and page renders at once.
#   OPENLAD_PDF_WATERMARK_REMOVAL=0   disable the pre-pass (kill switch)
# The rails below bound what a single cleaning pass may remove; anything that
# trips a rail leaves the page (or the document) untouched and is reported as a
# text-integrity warning so the document is marked degraded instead of serving
# silently broken text.
PDF_WATERMARK_CONFIG = {
    "enabled": os.environ.get("OPENLAD_PDF_WATERMARK_REMOVAL", "1").strip().lower()
               in ("1", "on", "true"),
    # A signature must appear on at least this fraction of pages (and never on
    # fewer than min_pages) before it is treated as a watermark.
    "min_repetition_ratio": 0.6,
    "min_pages": 2,
    # Repetition must be geometric too: same position (points) and same angle.
    "position_tolerance": 5.0,
    "min_angle_consistency": 0.7,
    # Text more than this far from horizontal/vertical counts as rotated.
    "angle_threshold_deg": 15.0,
    # Soft signals only raise a candidate's score; they can never trigger
    # removal on their own. Alpha comes from the page's ExtGState (/ca, /CA):
    # groups rendered at or below alpha_signal_threshold get the boost.
    "alpha_signal_threshold": 0.8,
    "alpha_score_boost": 0.2,
    # An enclosing /Artifact <</Subtype /Watermark>> marked-content block is
    # the producer declaring the watermark. It always boosts the score;
    # artifact_exempts_rotation additionally lets such a declaration waive
    # the rotation requirement (off by default: horizontal repeated text
    # stays with the line-level sanitizer until evidence says otherwise).
    "artifact_score_boost": 0.3,
    "artifact_exempts_rotation": False,
    # A single group larger than this is never considered a watermark.
    "max_block_bytes": 4096,
    # Within one signature, text volume may vary (a watermark drawn twice inside
    # its group doubles the count) but not by more than this factor.
    "max_size_ratio": 3.0,
    # Per-document ceiling on removed text volume, and the minimum text a page
    # must keep: a page that would be emptied or left with a negligible
    # remainder is not cleaned (it is reported instead).
    "min_remaining_page_bytes": 64,
    "max_document_text_loss": 0.5,
}

# =============================================================================
# Text Quality Configuration
# =============================================================================
TEXT_QUALITY_CONFIG = {
    "garbled_threshold": 0.05,
    "min_dictionary_hit_rate": 0.3,
    "enable_ocr_fallback": True,
    # Unmapped font glyphs (`(cid:NNN)`): valid ASCII, so the garbled-character
    # checks above cannot see them. At/above the page threshold the glyph tokens
    # are stripped and the readable remainder is kept; only when fewer than
    # `unmapped_glyph_min_remaining_chars` non-space characters survive is the
    # page treated as unreadable. A fact whose own source line is at/above the
    # fact threshold is dropped even when its page is mostly fine.
    "unmapped_glyph_page_threshold": 0.10,
    "unmapped_glyph_min_remaining_chars": 50,
    "unmapped_glyph_fact_threshold": 0.30,
}

# =============================================================================
# Rate Limiting & Agent Configuration
# =============================================================================
RATE_LIMIT_CONFIG = {
    "query_per_minute": 30,
    "upload_per_minute": 10,
    "max_query_length": 2000,
}

# Login rate limit (dual-track: per-username + per-IP). Throttle only, no lockout.
# Lenient defaults for internal-network deployment; overridable via env vars.
LOGIN_RATE_LIMIT = {
    "username_per_minute": int(os.environ.get("OPENLAD_LOGIN_USER_PER_MIN", "5")),
    "ip_per_minute": int(os.environ.get("OPENLAD_LOGIN_IP_PER_MIN", "20")),
}

# API Key lifecycle. Default TTL for newly created users (days).
# 0 / negative = never expires. Preset options surfaced in the admin UI.
API_KEY_CONFIG = {
    "default_ttl_days": int(os.environ.get("OPENLAD_API_KEY_TTL_DAYS", "90")),
}

# =============================================================================
# Multi-Tenant Configuration
# =============================================================================
TENANT_CONFIG = {
    "default_storage_quota_mb": int(os.environ.get("OPENLAD_DEFAULT_QUOTA_MB", "10240")),
    "max_tenants": int(os.environ.get("OPENLAD_MAX_TENANTS", "100")),
}

# =============================================================================
# Plugin Configuration
# =============================================================================
PLUGIN_CONFIG = {
    "industries_scan_dirs": [
        str(INDUSTRIES_DIR),
        # Extra closed-source industry pack dirs (private packs live outside
        # this repo; never committed here). Colon-separated, e.g.
        # OPENLAD_INDUSTRIES_DIRS=/srv/packs:/srv/more
        *[d for d in os.environ.get("OPENLAD_INDUSTRIES_DIRS", "").split(os.pathsep) if d],
    ],
}

ensure_dirs()


class Settings:
    """Unified configuration access point"""
    BASE_DIR = BASE_DIR
    DATA_DIR = DATA_DIR
    SYSTEM_DB_PATH = SYSTEM_DB_PATH
    TENANTS_DIR = TENANTS_DIR
    LOG_DIR = LOG_DIR
    UPLOAD_DIR = UPLOAD_DIR
    INDUSTRIES_DIR = INDUSTRIES_DIR
    STATIC_DIR = STATIC_DIR
    IMAGES_DIR = IMAGES_DIR

    LLM_BASE_URL = LLM_BASE_URL
    LLM_MODEL_NAME = LLM_MODEL_NAME
    EMBEDDING_API_BASE = EMBEDDING_API_BASE
    EMBEDDING_MODEL_NAME = EMBEDDING_MODEL_NAME
    CHART_VLM_BASE_URL = CHART_VLM_BASE_URL
    CHART_VLM_MODEL_NAME = CHART_VLM_MODEL_NAME
    LLM_REQUEST_TIMEOUT = LLM_REQUEST_TIMEOUT
    EMBEDDING_REQUEST_TIMEOUT = EMBEDDING_REQUEST_TIMEOUT

    API_HOST = API_HOST
    API_PORT = API_PORT
    CORS_ORIGINS = CORS_ORIGINS

    OCR_CONFIG = OCR_CONFIG
    LAYOUT_CONFIG = LAYOUT_CONFIG
    FORMULA_CONFIG = FORMULA_CONFIG
    CHART_CONFIG = CHART_CONFIG
    PDF_WATERMARK_CONFIG = PDF_WATERMARK_CONFIG
    TEXT_QUALITY_CONFIG = TEXT_QUALITY_CONFIG
    CONTEXT_CONFIG = CONTEXT_CONFIG
    EMBEDDING_CONFIG = EMBEDDING_CONFIG
    RATE_LIMIT_CONFIG = RATE_LIMIT_CONFIG
    LOGIN_RATE_LIMIT = LOGIN_RATE_LIMIT
    API_KEY_CONFIG = API_KEY_CONFIG
    TENANT_CONFIG = TENANT_CONFIG
    PLUGIN_CONFIG = PLUGIN_CONFIG
    PLANNER_CONFIG = PLANNER_CONFIG
    ROUTER_CONFIG = ROUTER_CONFIG
    AGENTIC_CONFIG = AGENTIC_CONFIG

    MAX_RESULTS_CAP = MAX_RESULTS_CAP

    # Query concurrency policy config
    LLM_MAX_CONCURRENT = LLM_MAX_CONCURRENT
    QUERY_CONCURRENCY_MODE = QUERY_CONCURRENCY_MODE
    QUERY_MAX_CONCURRENT = QUERY_MAX_CONCURRENT

    @staticmethod
    def ensure_dirs():
        ensure_dirs()

    @staticmethod
    def get_tenant_data_dir(tenant_id: str) -> Path:
        """Resolve a tenant's data directory, rejecting any id that escapes TENANTS_DIR.

        The id reaches here straight from URL path parameters (``DELETE
        /admin/tenants/{tenant_id}``) and is later handed to ``shutil.rmtree``.
        A bare ``Path`` join accepts three shapes that escape the tenants root:

        - ``"../../foo"``  — relative traversal
        - ``"/tmp/evil"``  — an absolute path replaces the whole prefix, because
          ``Path("/a") / "/tmp/x" == Path("/tmp/x")``
        - ``".."``         — resolves to ``data/`` itself, so a hard delete would
          remove every tenant at once

        Validating the shape (not just the resolved path) is what makes the
        rejection unconditional: it fails even when the target does not exist yet,
        which a post-``resolve()`` prefix check alone would let through.
        """
        if not isinstance(tenant_id, str) or not _TENANT_ID_RE.fullmatch(tenant_id):
            raise ValueError(f"invalid tenant_id: {tenant_id!r}")
        # Read the module-level root. It is the same value as
        # ``Settings.TENANTS_DIR`` (assigned at class-body time), and unlike the
        # class attribute it survives ``importlib.reload`` in a way every
        # reader agrees on: a reload rebinds this module's globals and both the
        # class and the ``settings`` instance are rebuilt from them, so
        # resolving here keeps a reloaded module and its callers in step.
        root = TENANTS_DIR.resolve()
        candidate = (root / tenant_id).resolve()
        if candidate.parent != root:
            raise ValueError(f"invalid tenant_id (escapes tenants root): {tenant_id!r}")
        return candidate

    @staticmethod
    def get_tenant_db_path(tenant_id: str) -> Path:
        return Settings.get_tenant_data_dir(tenant_id) / "metadata.db"

    @staticmethod
    def get_tenant_vec_db_path(tenant_id: str) -> Path:
        return Settings.get_tenant_data_dir(tenant_id) / "vectors.vec.db"

    @staticmethod
    def get_tenant_documents_dir(tenant_id: str) -> Path:
        return Settings.get_tenant_data_dir(tenant_id) / "documents"

    @staticmethod
    def get_tenant_images_dir(tenant_id: str) -> Path:
        return Settings.get_tenant_data_dir(tenant_id) / "images"


settings = Settings()
