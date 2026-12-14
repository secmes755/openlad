"""
Four-Level Knowledge Pyramid Index Builder
Multi-tenant + industry plugin system adapter
"""
import gc
import hashlib
import logging
import threading
import time
from pathlib import Path
from typing import Any

from PIL import Image

from ..config import (
    CLASSIFICATION_CONFIDENCE_FLOOR,
    INGEST_MAX_WORKERS,
    SECTION_ENTITY_HARVEST_ENABLED,
    settings,
)
from ..db.tenant_db import get_tenant_metadata_db, get_tenant_vector_db
from ..models import get_model_client
from ..plugins import get_plugin_registry
from ..text_keywords import extract_keywords
from . import title_deriver
from .classifier import DocumentClassifier
from .layout import ChartAnalyzer, FormulaRecognizer, LayoutAnalyzer
from .parser import DocumentParser, ParsedDocument, ParsedPage
from .preprocessing import DocumentPreprocessor, PagePreprocessResult
from .text_quality import strip_unmapped_glyphs, unmapped_glyph_ratio

logger = logging.getLogger(__name__)

# Values callers pass as `industry=` to mean "no pack in particular" rather than
# "a pack I expect to exist": they must not raise a resolution warning.
NO_OP_INDUSTRY_HINTS = {"", "auto", "default", "general", "generic", "none"}


def _may_route_by_category(classification: dict, declared_pack_warnings: list[str]) -> bool:
    """May the extraction pack be picked from the INFERRED document category?

    Only when the caller declared nothing (or declared something that
    resolved), the classifier actually classified the document, and it was
    confident enough. An inferred label is a guess, and choosing extraction
    vocabulary from a guess is how a semiconductor datasheet got processed with
    financial vocabulary.
    """
    if declared_pack_warnings:
        return False
    if not classification or classification.get("unknown"):
        return False
    try:
        confidence = float(classification.get("confidence") or 0.0)
    except (TypeError, ValueError):
        return False
    return confidence >= CLASSIFICATION_CONFIDENCE_FLOOR


def _strip_unmapped_glyph_layer(text: str) -> tuple[str, bool, float]:
    """Remove unmapped glyph codes and decide whether anything readable remains.

    ``(cid:NNN)`` is what a reader shows for a glyph with no ToUnicode mapping —
    ordinary ASCII, so the garbled-character checks cannot see it. Annual-report
    pages often mix dense glyph-code figure labels with real prose, so the page
    is cleaned first; it is dropped only when the readable remainder is too small
    to index. Returns ``(text_to_index, unreadable, glyph_ratio)``.
    """
    ratio = unmapped_glyph_ratio(text)
    threshold = settings.TEXT_QUALITY_CONFIG["unmapped_glyph_page_threshold"]
    if ratio < threshold:
        return text, False, ratio
    stripped = strip_unmapped_glyphs(text)
    remaining = len("".join(stripped.split()))
    min_remaining = settings.TEXT_QUALITY_CONFIG.get("unmapped_glyph_min_remaining_chars", 50)
    if remaining < min_remaining:
        return "", True, ratio
    return stripped, False, ratio


class DocumentIndexBuilder:
    """Document index builder (two layers: L2 content index + vector embeddings)"""

    def __init__(self, tenant_id: str = None):
        # No ``self.tenant_id``: the builder is an app-state singleton, so a
        # "current tenant" field would be whichever ingest touched it last,
        # and any code reading it back could act on another tenant's id.
        # Every method takes the tenant explicitly; ``_require_tenant``
        # refuses to guess when one is not supplied.
        self.model_client = get_model_client()
        self.parser = DocumentParser()
        self.classifier = DocumentClassifier()
        self.preprocessor = DocumentPreprocessor()
        self.layout_analyzer = LayoutAnalyzer(settings.LAYOUT_CONFIG)
        self.formula_recognizer = FormulaRecognizer()
        self.chart_analyzer = ChartAnalyzer(settings.CHART_CONFIG)
        # Per-tenant ingestion locks. The builder is an app-state
        # singleton and ingestion mutates shared per-ingest state, so
        # concurrent ingests for one tenant must serialize; different
        # tenants still run fully in parallel. Entries are never evicted
        # — one lock per tenant is negligible.
        self._ingest_locks = {}
        self._ingest_locks_guard = threading.Lock()

        # Heading/table vocabulary is pack data; core keeps only the parsing
        # mechanism. Absent rules leave these features disabled rather than
        # silently falling back to one language's grammar.
        self._heading_numerals = {}
        self._heading_levels = {}
        self._default_heading_level = 2
        self._table_caption_pattern = ""
        self._table_marker_pattern = ""
        self._numbered_heading_pattern = ""
        self._load_structure_vocabulary()

    def _load_structure_vocabulary(self) -> None:
        """Refresh heading/table vocabulary from the active pack."""
        from ..plugins import get_generic_ingestion_rules
        rules = get_generic_ingestion_rules()
        self._heading_numerals = {
            str(k): v for k, v in (rules.get("heading_numerals") or {}).items()}
        self._heading_levels = {
            str(k): v for k, v in (rules.get("heading_levels") or {}).items()}
        self._default_heading_level = int(
            rules.get("default_heading_level", 2) or 2)
        self._table_caption_pattern = str(
            rules.get("table_caption_pattern") or "")
        self._table_marker_pattern = str(
            rules.get("table_marker_pattern") or "")
        self._numbered_heading_pattern = str(
            rules.get("numbered_heading_pattern") or "")

    def _heading_number_value(self, numerals: str) -> int:
        """Map a pack-declared numeral word to its integer value."""
        if not hasattr(self, "_heading_numerals"):
            self._load_structure_vocabulary()
        return int(self._heading_numerals.get(str(numerals), 0))

    def _heading_level_for_unit(self, unit: str) -> int:
        if not hasattr(self, "_heading_levels"):
            self._load_structure_vocabulary()
        return int(self._heading_levels.get(str(unit),
                                             self._default_heading_level))

    def _ingest_lock(self, tid: str) -> threading.RLock:
        """Return the tenant's ingestion lock.

        RLock because build_index nests inside ingest_document on the
        same thread; a different thread blocks until the tenant's
        in-flight ingest finishes. Blocking wait, no timeout: uploads run
        in background tasks, so queuing does not degrade the request path.
        """
        with self._ingest_locks_guard:
            lock = self._ingest_locks.get(tid)
            if lock is None:
                lock = threading.RLock()
                self._ingest_locks[tid] = lock
            return lock

    @staticmethod
    def _require_tenant(tenant_id: str | None) -> str:
        """Return the tenant id or refuse to proceed without one.

        Ingestion writes documents into a tenant's databases. Guessing the
        tenant (previously: fall back to a field the last ingest set, then
        to "default") risks writing into the wrong tenant, which is worse
        than failing the request. Callers pass the id explicitly.
        """
        if not tenant_id:
            raise ValueError(
                "a tenant id is required for ingestion; the builder no longer "
                "keeps a current-tenant field, and guessing would risk writing "
                "into another tenant")
        return tenant_id

    def _get_dbs(self, tenant_id: str = None):
        """Get tenant databases"""
        tid = self._require_tenant(tenant_id)
        return get_tenant_metadata_db(tid), get_tenant_vector_db(tid)

    def ingest_document(self, file_path: str, tenant_id: str = None,
                        industry_hint: str = None,
                        auto_confirm: bool = False,
                        progress_callback=None,
                        title: str | None = None) -> dict[str, Any]:
        """Complete document ingestion workflow

        Serialized per tenant: concurrent ingests for one tenant queue on
        a per-tenant lock instead of racing shared ingestion state (chart
        analyzer wiring, OCR temp files, metadata writes). Different
        tenants run fully in parallel. Blocking wait, no timeout: uploads
        run in background tasks, so queuing does not degrade requests.

        title: optional explicit document title. When provided it takes
        highest priority; otherwise the title is derived from filename +
        L1 summary via structured LLM extraction (see build_index).
        """
        tid = self._require_tenant(tenant_id)
        with self._ingest_lock(tid):
            return self._ingest_document_impl(
                file_path, tenant_id, industry_hint, auto_confirm,
                progress_callback, title)

    def _ingest_document_impl(self, file_path: str, tenant_id: str,
                              industry_hint: str,
                              auto_confirm: bool,
                              progress_callback,
                              title: str | None) -> dict[str, Any]:
        tid = self._require_tenant(tenant_id)

        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        metadata_db, _ = self._get_dbs(tid)

        # 1. Compute file MD5
        file_hash = self._compute_file_hash(file_path)

        # 2. Check if already imported
        existing_doc = metadata_db.get_document_by_hash(file_hash)
        if existing_doc:
            logger.info(f"File already imported (duplicate skipped): {path.name} -> doc_id={existing_doc['id']}")
            return {
                "doc_id": existing_doc["id"],
                "status": "already_imported",
                "file_hash": file_hash,
                "filename": path.name,
                "message": f"This file was already imported at {existing_doc.get('created_at', 'unknown')}, skipping"
            }

        # 3. Parse document
        logger.info(f"Parsing document: {file_path}")
        parsed_doc = self.parser.parse(file_path)

        # Generate document ID
        doc_id = self._generate_doc_id(parsed_doc)

        # 4. Preprocess
        logger.info(f"OpenLAD: Preprocessing document: {path.name}")
        preprocessed_pages = self._preprocess_document(
            parsed_doc, doc_id, images_dir=settings.get_tenant_images_dir(tid)
        )

        # 5. Save preliminary info
        text_source = self._determine_text_source(preprocessed_pages)
        metadata_db.save_document(
            doc_id=doc_id,
            filename=parsed_doc.filename,
            original_path=parsed_doc.original_path,
            status="pending_meta",
            file_hash=file_hash,
            text_source=text_source,
            industry_package_id=industry_hint
        )

        result = {
            "doc_id": doc_id,
            "status": "pending_meta",
            "filename": parsed_doc.filename,
            "total_pages": parsed_doc.total_pages,
            "file_hash": file_hash,
            "text_source": text_source,
        }

        # If auto_confirm, start building index immediately
        if auto_confirm:
            try:
                return self.build_index(doc_id, parsed_doc, preprocessed_pages,
                                        industry_hint, progress_callback,
                                        file_hash=file_hash, tenant_id=tid,
                                        title=title)
            except Exception:
                # The pending_meta row was created by this call, before any
                # index was built. Leaving it (and its file_hash) behind makes a
                # later upload of the same file look like a duplicate, so the
                # API deletes the new upload and the file can never be retried.
                # Roll the preliminary row back; the original exception is what
                # the caller must see.
                logger.exception(
                    "Index build failed for doc %s; removing preliminary "
                    "ingest row so the file can be retried", doc_id)
                try:
                    metadata_db.delete_document(doc_id)
                except Exception:
                    # Cleanup must never hide the ingest failure. Even if the
                    # delete fails, dedup ignores pending_meta/failed states.
                    logger.exception(
                        "Failed to remove preliminary ingest row for doc %s",
                        doc_id)
                raise

        return result

    def build_index(self, doc_id: str, parsed_doc: ParsedDocument = None,
                    preprocessed_pages: list = None,
                    industry_hint: str = None,
                    progress_callback=None,
                    file_hash: str = None,
                    tenant_id: str = None,
                    title: str | None = None) -> dict[str, Any]:
        """Build document index (two layers: L2 content index + vector embeddings)

        Supports progress_callback(progress_percent, message) for reporting progress.
        file_hash: MD5 hash of the file, passed from ingest_document to avoid
        overwriting due to DB readback failures.
        tenant_id: required for thread-safe multi-tenant support.
        title: optional explicit document title (highest priority). When absent,
        derived from filename + L1 summary via structured LLM extraction,
        falling back to filename-derived title.

        Runs under the tenant's ingestion lock (RLock — re-entrant when
        reached from ingest_document on the same thread) so a direct caller
        cannot interleave with an in-flight ingest for the same tenant.
        """
        tid = self._require_tenant(tenant_id)
        with self._ingest_lock(tid):
            return self._build_index_impl(
                doc_id, parsed_doc, preprocessed_pages, industry_hint,
                progress_callback, file_hash=file_hash, tenant_id=tenant_id,
                title=title)

    def _build_index_impl(self, doc_id: str, parsed_doc: ParsedDocument = None,
                    preprocessed_pages: list = None,
                    industry_hint: str = None,
                    progress_callback=None,
                    file_hash: str = None,
                    tenant_id: str = None,
                    title: str | None = None) -> dict[str, Any]:
        tid = self._require_tenant(tenant_id)

        def _report(p, msg):
            if progress_callback:
                try:
                    progress_callback(p, msg)
                except Exception:
                    pass

        logger.info(f"Building index for doc: {doc_id}")
        metadata_db, vector_db = self._get_dbs(tid)

        _report(10, "Parsing document")
        if parsed_doc is None:
            doc = metadata_db.get_document(doc_id)
            if not doc:
                raise ValueError(f"Document not found: {doc_id}")
            parsed_doc = self.parser.parse(doc["original_path"])

        _report(20, "Preprocessing pages")
        if preprocessed_pages is None:
            preprocessed_pages = self._preprocess_document(
                parsed_doc, doc_id, images_dir=settings.get_tenant_images_dir(tid)
            )

        # Load industry plugin
        plugin = None
        registry = get_plugin_registry()
        declared_pack_warnings: list[str] = []
        if industry_hint:
            plugin = registry.get_plugin(industry_hint)
            if plugin is None and str(industry_hint).strip().lower() not in NO_OP_INDUSTRY_HINTS:
                # Do not substitute another pack silently. Falling through to
                # category routing is how every semiconductor datasheet ended up
                # processed with financial vocabulary; a declaration that cannot
                # bind is a caller error and must be visible.
                declared_pack_warnings.append(
                    f"declared industry {industry_hint!r} matches no loaded pack; "
                    f"no pack-specific processing was applied "
                    f"(loaded: {', '.join(sorted(registry.list_plugins())) or 'none'})")

        # Auto-detect industry plugin when no explicit hint is provided.
        # This lets industry packages with detect_document_subtype() hooks
        # (e.g., schematics) take over without forcing users to select the
        # package manually, while leaving generic documents unchanged.
        if plugin is None and parsed_doc is not None:
            plugin = registry.detect_plugin_for_document(parsed_doc)
        if plugin is not None:
            # Layer the always-on generic base pack under the selected pack
            plugin = registry.compose_with_base(plugin)

        # L2: Page-level processing
        _report(30, "Building L2 page index")

        # L2 owns the 30 -> 50 band of the progress scale. It runs one LLM call
        # per page, so on a document of a few thousand pages the bar would
        # otherwise sit at 30 for tens of minutes with no signal that work is
        # happening. Map pages-completed onto the band instead.
        def _l2_progress(done, total):
            if total <= 0:
                return
            pct = 30 + int(20 * done / total)
            _report(min(pct, 50), f"Analyzing pages {done}/{total}")

        l2_results, page_loss_warnings = self._build_l2(
            doc_id, parsed_doc, preprocessed_pages, tid, plugin,
            on_page_done=_l2_progress)

        # Document classification
        # V5.0: Generate document-level summary before classification
        _report(50, "Generating document summary")
        logger.info(f"[SUMMARY] Generating document-level summary for: {parsed_doc.filename}")
        doc_summary = self._generate_document_summary(doc_id, parsed_doc, l2_results)
        logger.info(f"[SUMMARY] Document summary length: {len(doc_summary)} chars")

        _report(55, "Classifying document")
        logger.info(f"[CLASSIFY] Starting classification: {parsed_doc.filename}")
        content_sample = self._get_content_sample_for_doc(doc_id, parsed_doc)
        classification = self.classifier.classify(
            filename=parsed_doc.filename,
            title=self._extract_title(parsed_doc.filename),
            content_sample=content_sample,
            plugin=plugin
        )
        logger.info(f"[CLASSIFY] Result: L1={classification['category_level1']}, "
                   f"L2={classification['category_level2']}, L3={classification['category_level3']}")

        # Spec-fact extraction runs AFTER classification. The extractor's
        # vocabulary lives in the industry pack (core stays industry-agnostic),
        # but documents no detect hook claims (e.g. datasheets) reach this
        # point with plugin=None. Only then may the classified category pick the
        # pack (the same category→pack matching as query-time routing) — and only
        # when the caller declared nothing unresolvable and the classification is
        # neither unknown nor low-confidence: extraction vocabulary taken from a
        # guessed label is worse than no vocabulary. Fully local, rule-based
        # (no LLM), and failure never blocks ingest.
        extraction_plugin = plugin
        if extraction_plugin is None and _may_route_by_category(classification,
                                                                declared_pack_warnings):
            extraction_plugin = registry.resolve_plugin_for_categories(
                [classification.get("category_level3"),
                 classification.get("category_level2"),
                 classification.get("category_level1")])
            if extraction_plugin is not None:
                composed = registry.compose_with_base(extraction_plugin)
                if composed is not None:
                    extraction_plugin = composed
                logger.info(f"[BUILDER] Resolved industry plugin "
                            f"'{extraction_plugin.manifest.id}' for spec-fact "
                            f"extraction from document category")
        spec_fact_warnings = self._extract_spec_facts(doc_id, l2_results, tid,
                                                      extraction_plugin, parsed_doc, title)

        # Generate L2 page vector embeddings
        _report(75, "Generating L2 vector embeddings")
        embed_warnings = self._build_embeddings(doc_id, l2_results, tid) or []

        # Update document status
        _report(95, "Saving index results")
        text_source = self._determine_text_source(preprocessed_pages)
        # No placeholder: an unrecognised document stores NULL rather than the
        # literal "Other", so nothing downstream can mistake it for a category.
        doc_type = classification.get("category_level2")
        existing_doc = metadata_db.get_document(doc_id)
        # Prefer passed-in file_hash (from ingest_document, guaranteed non-None)
        final_hash = file_hash or (existing_doc.get("file_hash") if existing_doc else None)
        # Title derivation chain (priority):
        #   1. explicit title param (upload API)
        #   2. structured LLM extraction from L1 summary + filename
        #   3. filename-derived title (existing behavior, unchanged fallback)
        doc_title = self._derive_title(parsed_doc.filename, doc_summary, classification, title)
        logger.info(f"[TITLE] doc={doc_id[:8]} final_title={doc_title!r}")
        # verified = ingested with zero *content* anomalies; degraded = the
        # pipeline completed but indexable content was lost (details in
        # ingest_warnings, consumed by retrieval so answers can flag incomplete
        # sources). Declaration/config warnings are observability only: they must
        # not flip a document with complete content to degraded.
        content_warnings = self._collect_ingest_warnings(embed_warnings, parsed_doc.metadata,
                                                         page_loss_warnings, spec_fact_warnings)
        config_warnings = list(declared_pack_warnings or [])
        doc_status, warning_metadata = self._ingest_warning_metadata(content_warnings, config_warnings)
        doc_metadata = dict(parsed_doc.metadata or {})
        doc_metadata.pop("visual_transcription_warnings", None)
        doc_metadata.pop("parse_warnings", None)
        doc_metadata.update(warning_metadata)
        # Observability: why this document did or did not get pack-specific
        # processing, kept next to the stored labels so a wrong or absent
        # routing decision stays diagnosable after the fact.
        doc_metadata["classification"] = {
            "confidence": classification.get("confidence"),
            "unknown": bool(classification.get("unknown")),
            "declared_industry": industry_hint,
            "extraction_pack": (extraction_plugin.manifest.id
                                if extraction_plugin is not None else None),
        }
        if config_warnings:
            doc_metadata["classification"]["declaration_warnings"] = config_warnings
        metadata_db.save_document(
            doc_id=doc_id,
            filename=parsed_doc.filename,
            original_path=parsed_doc.original_path,
            title=doc_title,
            doc_type=doc_type,
            metadata=doc_metadata,
            status=doc_status,
            file_hash=final_hash,
            text_source=text_source,
            category_level1=classification["category_level1"],
            category_level2=classification["category_level2"],
            category_level3=classification["category_level3"],
            industry_package_id=industry_hint,
            summary=doc_summary
        )

        _report(100, "Document processing complete")
        logger.info(f"Index built for doc: {doc_id}")

        # Industry package document complete callback
        if plugin and hasattr(plugin.ingestion, 'on_document_complete'):
            try:
                plugin.ingestion.on_document_complete(doc_id, metadata_db)
            except Exception as e:
                logger.warning(f"[BUILDER] Industry package on_document_complete callback failed: {e}")

        gc.collect()
        try:
            import ctypes
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass

        return {
            "doc_id": doc_id,
            "status": doc_status,
            "l2_page_count": len(l2_results),
            "text_source": text_source
        }

    def _preprocess_document(self, parsed_doc: ParsedDocument,
                            doc_id: str, images_dir=None) -> list[Any]:
        """Concurrently preprocess all pages of the document"""
        import threading
        from concurrent.futures import ThreadPoolExecutor

        # Page renders are tenant-scoped: the authenticated /images/{filename}
        # endpoint serves only from the tenant images dir, so writes must land
        # there too (fall back to the legacy global dir when unset).
        img_dir = Path(images_dir) if images_dir else settings.IMAGES_DIR
        img_dir.mkdir(parents=True, exist_ok=True)

        _thread_local = threading.local()

        def _get_preprocessor():
            if not hasattr(_thread_local, 'preprocessor'):
                _thread_local.preprocessor = DocumentPreprocessor()
            _thread_local.preprocessor.images_dir = img_dir
            return _thread_local.preprocessor

        def _process_page(idx: int):
            page = parsed_doc.pages[idx]
            page_class = page.content_dict.get('page_class', 'TEXT')

            if page_class == 'BLANK':
                # Blank pages have no extractable content; skip OCR and image correction
                # entirely to avoid wasting compute. Still persist a placeholder image
                # so downstream consumers expecting a page_image_path do not break.
                result = PagePreprocessResult()
                result.page_num = page.page_num
                result.raw_text = ""
                result.text_source = "blank"
                page_image = getattr(page, 'page_image', None)
                if page_image is None:
                    page_image = Image.new('RGB', (800, 1000), color='white')
                image_filename = f"{doc_id}_p{page.page_num}.png" if doc_id else f"page_{page.page_num}.png"
                image_path = img_dir / image_filename
                page_image.save(image_path, "PNG")
                result.page_image_path = str(image_path)
                return page.page_num, result

            force_ocr = not page.raw_text or len(page.raw_text.strip()) < 20
            page_image = getattr(page, 'page_image', None)
            if page_image is None:
                page_image = Image.new('RGB', (800, 1000), color='white')

            preprocessor = _get_preprocessor()
            result = preprocessor.preprocess_pdf_page(
                page_image=page_image,
                page_num=page.page_num,
                direct_text=page.raw_text,
                force_ocr=force_ocr,
                doc_id=doc_id
            )
            return page.page_num, result

        max_workers = min(INGEST_MAX_WORKERS, len(parsed_doc.pages))
        if max_workers < 1:
            max_workers = 1
        page_results = {}
        preprocess_failures: dict[int, str] = {}

        if max_workers > 1:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {executor.submit(_process_page, i): i for i in range(len(parsed_doc.pages))}
                for future in futures:
                    try:
                        page_num, result = future.result()
                        page_results[page_num] = result
                    except Exception as e:
                        failed = parsed_doc.pages[futures[future]].page_num
                        preprocess_failures[failed] = f"{type(e).__name__}: {e}"
                        logger.error(f"Page preprocess failed: {e}", exc_info=True)
        else:
            for i in range(len(parsed_doc.pages)):
                page_num, result = _process_page(i)
                page_results[page_num] = result

        if preprocess_failures:
            # This list is index-aligned with parsed_doc.pages, and
            # _analyze_single_page indexes into it, so a failed page cannot simply
            # be skipped: removing it would shift every later page's text onto the
            # wrong page number. Stop with the pages and causes named instead of
            # the bare KeyError the list comprehension used to raise.
            detail = "; ".join(f"page {num} ({why})" for num, why in sorted(preprocess_failures.items()))
            raise RuntimeError(
                f"Preprocessing failed for {len(preprocess_failures)} of "
                f"{len(parsed_doc.pages)} page(s) of {parsed_doc.filename!r}: {detail}"
            )

        # OCR failures are reported per page by the preprocessor but otherwise
        # never leave it: an empty transcription would be stored silently. Merge
        # them into the same content-warning channel parser uses for visual
        # transcription losses, so the builder marks the document degraded.
        ocr_warnings = []
        for page in parsed_doc.pages:
            result = page_results[page.page_num]
            metrics = getattr(result, "quality_metrics", None) or {}
            if metrics.get("ocr_unavailable"):
                ocr_warnings.append(
                    f"page {page.page_num}: OCR required but no OCR engine is "
                    f"available; page text may be missing")
            elif metrics.get("ocr_error"):
                ocr_warnings.append(
                    f"page {page.page_num}: OCR failed ({metrics['ocr_error']}); "
                    f"page text may be missing or unverified")
        if ocr_warnings:
            parsed_doc.metadata.setdefault(
                "visual_transcription_warnings", []).extend(ocr_warnings)

        return [page_results[page.page_num] for page in parsed_doc.pages]

    @staticmethod
    def _sanitize_page_text(text: str) -> str:
        """Sanitize page text: filter control chars + PUA garbage + deduplicate watermarks + table format optimization.

        Root cause: PDF text extraction preserves three types of noise:
        1. Format control characters (e.g. 0x01 SOH)
        2. PDF embedded font private encoding (Unicode PUA U+E000-U+F8FF)
        3. Repeated header/footer watermark lines
        4. Duplicate table content (plain text + Markdown table coexist)
        These wastes context quota and may interfere with FTS retrieval and LLM understanding.

        Strategy (generalized, not document-specific):
        1. Filter 0x00-0x1F control chars (keep \\n\\r\\t)
        2. Filter Unicode Private Use Area chars (U+E000-U+F8FF)
        3. Detect lines that repeat ≥3 times on a single page (>15 chars) as watermarks
        4. If page contains both plain text and Markdown tables, prefer Markdown format
        """
        if not text:
            return text

        # Step 1: filter control chars + PUA garbage
        def _is_valid_char(ch: str) -> bool:
            o = ord(ch)
            # Keep newline, carriage return, tab
            if ch in '\n\r\t':
                return True
            # Filter control chars 0x00-0x1F
            if o < 32:
                return False
            # Filter Unicode Private Use Area (PUA)
            # PDF embedded fonts often use PUA to encode math symbols; becomes garbage after extraction
            if 0xE000 <= o <= 0xF8FF:
                return False
            return True

        sanitized = ''.join(ch for ch in text if _is_valid_char(ch))

        # Step 2: watermark dedup (based on statistical features)
        lines = sanitized.split('\n')
        line_counts = {}
        for line in lines:
            stripped = line.strip()
            if len(stripped) > 15:  # Only consider long lines (short lines may be normal formatting)
                line_counts[stripped] = line_counts.get(stripped, 0) + 1

        # Mark lines that repeat ≥3 times as watermarks
        watermarks = {line for line, count in line_counts.items() if count >= 3}

        if watermarks:
            filtered_lines = []
            for line in lines:
                stripped = line.strip()
                if stripped in watermarks:
                    continue  # Remove watermark lines
                filtered_lines.append(line)
            sanitized = '\n'.join(filtered_lines)

        return sanitized


    def _build_l2(self, doc_id: str, parsed_doc: ParsedDocument,
                  preprocessed_pages: list, tid: str, plugin=None,
                  on_page_done=None) -> tuple[list[dict], list[str]]:
        """Build L2 layer: page-level processing.
        Returns (l2_results, warnings). A page whose analysis raised is left out
        of the index, so it is named in the warnings: without that the document
        would be recorded as complete while silently missing content.

        ``on_page_done`` (optional) is called once per analysed page as
        ``on_page_done(done, total)`` so the caller can surface progress. L2 is
        the longest ingest stage (one LLM call per page), so without it the
        progress bar sits at a single value for the whole run. The callback
        fires from the collecting thread only, so implementations need no lock.
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed
        metadata_db, vector_db = self._get_dbs(tid)

        # Clean up old data. Vector rows live in a second database keyed by
        # page_id, so deleting metadata alone leaves stale embeddings behind
        # whenever a document is re-indexed with the same doc_id.
        metadata_db.delete_document(doc_id)
        if vector_db is not None and hasattr(vector_db, "delete_doc_vectors"):
            vector_db.delete_doc_vectors(doc_id)

        # Industry package document subtype detection
        doc_subtype = None
        if plugin and hasattr(plugin.ingestion, 'detect_document_subtype'):
            try:
                doc_subtype = plugin.ingestion.detect_document_subtype(parsed_doc)
                if doc_subtype:
                    logger.info(f"[BUILDER] Industry package detected subtype '{doc_subtype}': {parsed_doc.filename}")
            except Exception as e:
                logger.warning(f"[BUILDER] Document subtype detection failed: {e}")

        # Phase 1: concurrent analysis
        def _analyze_single_page(idx: int):
            page = parsed_doc.pages[idx]
            preprocessed = preprocessed_pages[idx] if idx < len(preprocessed_pages) else None
            page_text = preprocessed.raw_text if preprocessed else page.raw_text

            # FIX: sanitize page text (control char filtering + watermark dedup)
            page_text = self._sanitize_page_text(page_text)
            original_page_text = page_text

            # A text layer can mix real prose with font glyph codes ((cid:NNN),
            # from a font with no ToUnicode map). Strip only the glyph tokens and
            # keep the readable remainder; drop the page only when the remainder
            # is too small to index. This keeps figure-label debris out of FTS /
            # vectors without deleting the body text around it.
            page_text, text_layer_unreadable, glyph_ratio = _strip_unmapped_glyph_layer(page_text)
            glyph_codes_stripped = page_text != original_page_text
            if glyph_codes_stripped and not text_layer_unreadable:
                logger.info(
                    "Page %s: stripped unmapped glyph codes (ratio=%.2f), kept %d readable chars",
                    page.page_num, glyph_ratio, len("".join(page_text.split()))
                )

            page_summary = ("" if text_layer_unreadable
                            else self._generate_page_summary(page_text, page.page_num))
            entities = [] if text_layer_unreadable else self._extract_entities(page_text, plugin)

            ocr_results = preprocessed.ocr_results if preprocessed else []
            layout_result = self.layout_analyzer.analyze(
                raw_text=page_text,
                page_num=page.page_num,
                ocr_results=ocr_results
            )

            # parser.py's page_class (CHART/IMAGE/TEXT/BLANK) is the authoritative
            # page type, so use it to override the layout analyzer's page_type
            # when available. A glyph-only text layer is not a blank page: the
            # page exists, its text layer is unreadable.
            page_class = getattr(page, 'content_dict', {}).get('page_class')
            if page_class == 'BLANK':
                layout_result.page_type = 'blank'
            elif text_layer_unreadable:
                layout_result.page_type = 'unreadable_text_layer'

            # Semantic-vision enrichment (formula->LaTeX, chart-region
            # description) runs on the MAIN LLM and is off by default
            # (text-only main LLM); OPENLAD_CHART_ANALYSIS=1 enables it on
            # deployments whose main LLM carries vision (mmproj).
            semantic_vision = (page_class != 'BLANK' and not text_layer_unreadable
                               and settings.CHART_CONFIG.get("enabled", False))

            formulas = self._extract_formulas(layout_result, doc_id) if semantic_vision else []

            charts = []
            if semantic_vision:
                try:
                    vlm_analysis = getattr(page, 'content_dict', {}).get("vlm_analysis")
                    if not (vlm_analysis and len(str(vlm_analysis).strip()) > 10):
                        page_image = self._get_page_image_for_analysis(page, preprocessed)
                        if page_image:
                            charts = self.chart_analyzer.analyze_page(
                                page_image=page_image,
                                layout_result=layout_result,
                                page_text=page_text,
                                doc_id=doc_id,
                                page_num=page.page_num,
                                images_dir=settings.get_tenant_images_dir(tid)
                            )
                            if charts and settings.CHART_CONFIG.get("append_to_raw_text", True):
                                enhanced_text = self.chart_analyzer.build_enhanced_text(page_text, charts)
                                page_text = enhanced_text
                except Exception as e:
                    logger.warning(f"Chart analysis failed for page {page.page_num}: {e}")

            content_json = layout_result.to_dict()
            content_json["unmapped_glyph_ratio"] = round(glyph_ratio, 4)
            content_json["unmapped_glyphs_stripped"] = glyph_codes_stripped
            content_json["formulas"] = formulas
            content_json["charts"] = [c.to_dict() for c in charts]

            # Pass parser's VLM classification results to content_json
            content_dict = getattr(page, 'content_dict', {})
            if content_dict.get("page_class"):
                content_json["page_class"] = content_dict["page_class"]
            if content_dict.get("vlm_analysis"):
                content_json["vlm_analysis"] = content_dict["vlm_analysis"]

            # Blank pages and pages with an unreadable text layer have no text to
            # index: clear anything derived from it, so no garbage reaches the
            # page index, the structure index or the chunks.
            if page_class == 'BLANK' or text_layer_unreadable:
                page_text = ""
                page_summary = ""
                entities = []
                content_json["charts"] = []
                content_json["formulas"] = []

            # Industry package page processing hook
            extra_data = None
            if plugin and hasattr(plugin.ingestion, 'process_page'):
                try:
                    page._doc_subtype = doc_subtype  # Pass document subtype
                    # Provide the rendered page image so industry packages can run
                    # vision models (e.g., VLM-based schematic analysis) without
                    # re-rendering. Core remains image-format agnostic.
                    page_image = self._get_page_image_for_analysis(page, preprocessed)
                    extra = plugin.ingestion.process_page(
                        page=page,
                        raw_text=page.raw_text or original_page_text,
                        layout_result=layout_result,
                        model_client=self.model_client,
                        page_image=page_image
                    )
                    if extra:
                        extra_data = {
                            "subtype": extra.get("subtype"),
                            "data": extra.get("data")
                        }
                        if extra.get("searchable_text"):
                            page_text = f"{page_text}\n\n{extra['searchable_text']}"
                            page_summary = f"{page_summary}\n{extra['searchable_text'][:500]}" if page_summary else extra['searchable_text'][:500]
                        if extra.get("page_type_override"):
                            layout_result.page_type = extra["page_type_override"]
                except Exception as e:
                    logger.warning(f"[BUILDER] Industry package page processing failed (page {page.page_num}): {e}")

            return {
                "page_num": page.page_num,
                "section_title": page.section_title,
                "page_summary": page_summary,
                "entities": entities,
                "content_json": content_json,
                "page_text": page_text,
                "page_type": layout_result.page_type,
                "text_source": preprocessed.text_source if preprocessed else "direct_extract",
                "ocr_confidence": preprocessed.ocr_confidence if preprocessed else None,
                "page_image_path": preprocessed.page_image_path if preprocessed else None,
                "formulas": formulas,
                "charts_count": len(charts),
                "extra_data": extra_data,
                "text_layer_unreadable": text_layer_unreadable,
            }

        max_workers = min(INGEST_MAX_WORKERS, len(parsed_doc.pages))
        if max_workers < 1:
            max_workers = 1
        page_results = {}
        failed_pages: list[int] = []
        total_pages = len(parsed_doc.pages)
        done_pages = 0

        def _on_done():
            nonlocal done_pages
            done_pages += 1
            if on_page_done:
                try:
                    on_page_done(done_pages, total_pages)
                except Exception:
                    pass

        if max_workers > 1:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {executor.submit(_analyze_single_page, i): i for i in range(len(parsed_doc.pages))}
                # as_completed so progress reflects pages finished, not the
                # order they were submitted (which is what the plain-iteration
                # form yielded, holding the bar until the first slow page).
                for future in as_completed(futures):
                    try:
                        result = future.result()
                        page_results[result["page_num"]] = result
                    except Exception as e:
                        failed_pages.append(parsed_doc.pages[futures[future]].page_num)
                        logger.error(f"Page analysis failed (page {failed_pages[-1]}): {e}", exc_info=True)
                    _on_done()
        else:
            for i in range(len(parsed_doc.pages)):
                try:
                    result = _analyze_single_page(i)
                    page_results[result["page_num"]] = result
                except Exception as e:
                    failed_pages.append(parsed_doc.pages[i].page_num)
                    logger.error(f"Page analysis failed (page {failed_pages[-1]}): {e}", exc_info=True)
                _on_done()

        # Phase 2: serial writes
        structure_index, explicit_sections = self._build_structure_index(doc_id, page_results, parsed_doc)
        l2_results = []
        unreadable_pages: list[int] = []

        for page_num in sorted(page_results.keys()):
            r = page_results[page_num]
            if r.get("text_layer_unreadable"):
                unreadable_pages.append(r["page_num"])
            page_structure = structure_index.get(page_num, {})
            structure_title = page_structure.get("title", "")
            section_title = structure_title if structure_title else r["section_title"]

            page_db_id = metadata_db.save_page(
                doc_id=doc_id,
                page_num=r["page_num"],
                section_title=section_title,
                section_level=page_structure.get("level", 0),
                section_path=page_structure.get("path", ""),
                is_table_header=page_structure.get("is_table", False),
                table_caption=page_structure.get("table_caption", ""),
                page_summary=r["page_summary"],
                entities=r["entities"],
                content_json=r["content_json"],
                raw_text=r["page_text"],
                page_type=r["page_type"],
                text_source=r["text_source"],
                ocr_confidence=r["ocr_confidence"],
                page_image_path=r["page_image_path"],
                extra_data=r.get("extra_data")
            )

            l2_results.append({
                "page_id": page_db_id,
                "page_num": r["page_num"],
                "summary": r["page_summary"],
                "page_type": r["page_type"],
                "formulas_count": len(r["formulas"]),
                "charts_count": r["charts_count"],
                "section_title": section_title,
                "page_text": r["page_text"]
            })

        self._save_structure_index_to_db(doc_id, structure_index, page_results, tenant_id=tid,
                                         explicit_sections=explicit_sections)
        # A page that failed analysis is missing content, not a page that never
        # existed. Report it so the document is marked degraded and retrieval can
        # flag the gap, rather than indexing the document as if it were complete.
        page_loss_warnings = []
        if failed_pages:
            page_loss_warnings.append(
                f"{len(failed_pages)} of {len(parsed_doc.pages)} page(s) failed analysis and are "
                f"missing from the index: {sorted(failed_pages)}"
            )
        # A page whose text layer still has no readable text after unmapped glyph
        # codes are removed is content missing from the index in the same sense
        # as a failed page; naming it keeps the loss visible instead of silent.
        if unreadable_pages:
            min_remaining = settings.TEXT_QUALITY_CONFIG.get("unmapped_glyph_min_remaining_chars", 50)
            page_loss_warnings.append(
                f"{len(unreadable_pages)} of {len(parsed_doc.pages)} page(s) have an unreadable "
                f"text layer (unmapped font glyphs, no ToUnicode map; fewer than "
                f"{min_remaining} readable characters remain after cleanup): {sorted(unreadable_pages)}"
            )
        return l2_results, page_loss_warnings

    def _extract_spec_facts(self, doc_id: str, l2_results: list, tid: str,
                            plugin, parsed_doc, title: str | None = None) -> list[str]:
        """Extract assertion-level spec facts from L2 page texts.

        Runs after classification so the industry plugin can be resolved from
        the classified category when no upload hint / detect hook claimed the
        document. The extractor strips VLM description blocks first and
        self-verifies every value against the original line — fully local,
        rule-based (no LLM, no external API). Failure never blocks ingest.

        Pages whose text layer is unmapped font glyphs are not used at all, and a
        fact whose own source line is mostly such glyphs is dropped: nothing there
        can be verified against the original, and a fact table of
        authoritative-looking noise is worse than a small one. Anything skipped is
        returned as a warning so the document is marked degraded and retrieval can
        say its sources are incomplete.
        """
        if not settings.CONTEXT_CONFIG.get("spec_facts_enabled", True):
            return []
        warnings: list[str] = []
        try:
            from .spec_facts_extractor import extract_spec_facts_from_text, infer_doc_entity
            page_threshold = settings.TEXT_QUALITY_CONFIG["unmapped_glyph_page_threshold"]
            fact_threshold = settings.TEXT_QUALITY_CONFIG["unmapped_glyph_fact_threshold"]
            metadata_db, _ = self._get_dbs(tid)
            entity_patterns = None
            extraction = None
            if plugin is not None:
                try:
                    entity_patterns = plugin.retrieval.get_entity_patterns() or None
                except Exception as e:
                    logger.warning(f"[BUILDER] get_entity_patterns failed (non-fatal): {e}")
                try:
                    extraction = plugin.retrieval.get_spec_extraction_config() or None
                except Exception as e:
                    logger.warning(f"[BUILDER] get_spec_extraction_config failed (non-fatal): {e}")
            # Document-level entity, matched by the active industry pack's patterns
            # (core stays industry-agnostic). The caller's title comes first, then
            # the filename: matching only ever saw the filename, so a corpus whose
            # filenames are opaque (uuids, internal ids) could never produce an
            # entity even when the title named one. No match means no entity.
            spec_entity = infer_doc_entity(
                title or "", filename=parsed_doc.filename,
                entity_patterns=entity_patterns) if parsed_doc else ""
            count = 0
            pages_skipped = 0
            facts_dropped = 0
            for r in l2_results:
                try:
                    page_text = r.get("page_text") or ""
                    if unmapped_glyph_ratio(page_text) >= page_threshold:
                        pages_skipped += 1
                        logger.warning(
                            f"[BUILDER] page {r.get('page_num')} has an unreadable text "
                            f"layer (unmapped font glyphs); no facts extracted from it")
                        continue
                    for fact in extract_spec_facts_from_text(
                            page_text, r["page_num"], spec_entity, doc_id,
                            extraction=extraction):
                        if unmapped_glyph_ratio(fact.get("source_text") or "") >= fact_threshold:
                            facts_dropped += 1
                            continue
                        metadata_db.insert_spec_fact(
                            doc_id=fact["doc_id"], entity=fact["entity"],
                            attribute=fact["attribute"], value=fact["value"],
                            page_num=fact["page_num"], source_text=fact["source_text"],
                            unit=fact.get("unit", ""),
                            extractor=fact.get("extractor", "rule"),
                            verified=fact["verified"])
                        count += 1
                except Exception as e:
                    logger.warning(f"spec fact extraction failed for page {r['page_num']}: {e}")
            logger.info(f"[BUILDER] spec-fact extraction: {count} facts "
                        f"({pages_skipped} pages skipped, {facts_dropped} facts dropped "
                        f"for unreadable text layer) "
                        f"(plugin={plugin.manifest.id if plugin else None}, "
                        f"entity={spec_entity!r})")
            if pages_skipped or facts_dropped:
                parts = []
                if pages_skipped:
                    parts.append(
                        f"pages skipped for an unreadable text layer "
                        f"(unmapped font glyphs, no ToUnicode map): "
                        f"{pages_skipped}/{len(l2_results)}")
                if facts_dropped:
                    parts.append(
                        f"facts dropped for unreadable source lines: {facts_dropped}")
                warnings.append("spec-fact extraction: " + "; ".join(parts))
        except Exception as e:
            logger.warning(f"[BUILDER] spec-fact extraction failed (non-fatal): {e}")
        return warnings

    def _build_structure_index(self, doc_id: str, page_results: dict[int, dict],
                                parsed_doc=None):
        """Build document structure index

        Returns: (structure_index, explicit_sections)
          structure_index: page_num -> page-level chapter info (for page labeling)
          explicit_sections: ordered section list with page ranges (TOC path only,
                             preserves multiple sections sharing one page), else None

        Forced LLM full analysis strategy:
        1. Prefer PDF bookmarks/TOC — if high quality
        2. Otherwise force LLM full analysis (ensuring highest quality)
        """
        # Attempt 1: PDF bookmarks/TOC
        toc = parsed_doc.metadata.get("toc", []) if parsed_doc else []
        if toc and len(toc) > 0:
            result, explicit_sections = self._build_structure_from_toc(doc_id, page_results, toc)
            if result and len(result) > 0:
                # Check TOC build quality: whether it covers most pages
                covered = sum(1 for s in result.values() if s.get("title"))
                coverage = covered / len(page_results) if page_results else 0
                if coverage >= 0.5:
                    logger.info(f"[STRUCTURE] Using PDF bookmarks to build structure index: {len(result)} pages, coverage {coverage:.1%}")
                    return result, explicit_sections
                else:
                    # FIX: Even if coverage is low, use PDF bookmarks and extrapolate to remaining pages
                    # This avoids slow LLM analysis in background tasks
                    logger.info(f"[STRUCTURE] PDF bookmark coverage {coverage:.1%}, extrapolating to remaining pages")
                    result = self._extrapolate_structure_to_all_pages(result, page_results)
                    if result:
                        logger.info(f"[STRUCTURE] Using extrapolated PDF bookmarks: {len(result)} pages")
                        return result, explicit_sections
                    logger.info("[STRUCTURE] PDF bookmark extrapolation failed, using LLM full analysis")
            else:
                logger.info("[STRUCTURE] PDF bookmarks empty or invalid, using LLM full analysis")

        # Force LLM full analysis (ensure highest quality) - DISABLED for background tasks
        # LLM analysis is too slow for background processing, use text rules instead
        logger.info(f"[STRUCTURE] LLM full analysis disabled for background tasks, using text rules: {doc_id[:8]}, {len(page_results)} pages")
        result = self._build_structure_from_text(doc_id, page_results)
        if result:
            logger.info(f"[STRUCTURE] Text rules structure complete: {len(result)} pages")
            return result, None

        # Final fallback: return empty structure index
        logger.warning("[STRUCTURE] All methods failed, returning empty structure index")
        return {}, None

    _NON_CONTENT_PATTERNS = [
        'table of content', 'contents', 'figure index', 'table index',
        'warranty disclaimer', 'declaration', 'confidential',
        'revision history', 'about this document', 'reference',
        'list of figures', 'list of tables', 'abbreviations',
    ]

    def _is_non_content_toc(self, title: str) -> bool:
        if not title:
            return True
        t_lower = title.lower().strip()
        if t_lower.startswith('_'):
            return True
        if t_lower.isdigit():
            return True
        for p in self._NON_CONTENT_PATTERNS:
            if p in t_lower:
                return True
        return False

    def _clean_section_title(self, title: str) -> str:
        """Clean section title: remove trailing page numbers, dots, extra spaces"""
        import re
        if not title:
            return ""
        # Remove trailing page numbers (e.g. "Overview  123")
        title = re.sub(r'\s+\d+\s*$', '', title)
        # Remove trailing dots
        title = re.sub(r'\.{2,}$', '', title)
        # Remove trailing whitespace
        title = title.strip()
        # Collapse multiple spaces
        title = re.sub(r'\s+', ' ', title)
        return title

    def _build_structure_from_toc(self, doc_id: str, page_results: dict[int, dict],
                                   toc: list):
        """
        Build structure index from PDF TOC/bookmarks.

        Returns: (structure_index, explicit_sections)
          structure_index: page_num -> page-level chapter info (for page labeling)
          explicit_sections: ordered section list — one entry per TOC item,
                             including multiple sections sharing the same page

        V5.0 Fixes:
        1. Same-page multi-chapter: collect ALL entries, merge into composite title
        2. Title pollution: clean trailing page numbers, dots, extra spaces
        3. End page calculation: based on next same-or-higher-level chapter
        4. Level inference: always infer from path depth (e.g. "1.2.4" -> L3)
        5. Full path construction: "1.2.4" -> "Chapter 1 > 1.2 > 1.2.4"
        """
        import re
        structure_index = {}
        max_page = max(page_results.keys()) if page_results else 0
        if not max_page:
            return structure_index, None

        valid_toc = []
        for entry in toc:
            if len(entry) < 3:
                continue
            level, title, page_num = entry
            if level < 1 or not title or not title.strip():
                continue
            if page_num < 1 or page_num > max_page:
                continue
            clean_title = self._clean_section_title(title.strip())
            if not clean_title or clean_title.isdigit():
                continue
            if self._is_non_content_toc(clean_title):
                continue
            valid_toc.append((level, clean_title, page_num))

        if not valid_toc:
            return structure_index, None

        # V5.0: Build full hierarchy map for path construction
        # path -> {level, title, page_num, parent_path}
        toc_entries = []
        path_map = {}  # path -> entry info

        for level, title, page_num in valid_toc:
            num_match = re.match(r'^(\d+(?:\.\d+)*)\s+(.+)', title)
            if num_match:
                path = num_match.group(1)
                display_title = self._clean_section_title(num_match.group(2).strip())
                # V5.0: ALWAYS infer level from path depth (e.g. "1.2.4" -> L3)
                # This is more reliable than PDF TOC metadata which often has incorrect levels
                inferred_level = len(path.split('.'))
                level = inferred_level  # Always use inferred level
            else:
                alpha_num_match = re.match(r'^([A-Z])\.(?:\d+)?\s+(.+)', title)
                if alpha_num_match:
                    path = alpha_num_match.group(1)
                    display_title = self._clean_section_title(alpha_num_match.group(2).strip())
                else:
                    path = title
                    display_title = title

            # V5.0: Build parent path for full hierarchy
            parent_path = ""
            if '.' in path:
                parent_path = '.'.join(path.split('.')[:-1])

            entry = {
                "page_num": page_num,
                "level": level,
                "path": path,
                "title": display_title,
                "raw_title": title,
                "parent_path": parent_path
            }
            toc_entries.append(entry)
            path_map[path] = entry

        # V5.0: Build full display path (e.g. "1.2.4" -> "Chapter 1 > 1.2 > 1.2.4")
        def build_full_path(entry):
            """Build full hierarchical path for display"""
            path = entry["path"]
            parts = []
            current = entry
            while current:
                parts.insert(0, f"{current['path']} {current['title']}")
                parent_path = current.get("parent_path", "")
                if parent_path and parent_path in path_map:
                    current = path_map[parent_path]
                else:
                    break
            return " > ".join(parts) if len(parts) > 1 else f"{path} {entry['title']}"

        # FIX: collect all chapter entries per page (fix same-page multi-chapter overwrite)
        page_entries = {}  # page_num -> list of entries
        for entry in toc_entries:
            pn = entry["page_num"]
            if pn not in page_entries:
                page_entries[pn] = []
            page_entries[pn].append(entry)

        # V5.0: Assign chapter info to each page with proper hierarchy
        for page_num in sorted(page_results.keys()):
            # A page can open several sections (a chapter boundary mid-page).
            # The page's subject is the FIRST section starting on it, not the
            # last one before the next page: taking the last made every earlier
            # section on that page unaddressable — a datasheet's "Graphics
            # Engine" page was filed under the "Video input interface" section
            # that merely began on the same page, so its content could not be
            # reached by searching for it.
            starting_here = page_entries.get(page_num, [])
            if starting_here:
                best_entry = starting_here[0]
                also_on_page = [e["title"] for e in starting_here[1:]]
            else:
                best_entry = None
                for entry in toc_entries:
                    if entry["page_num"] <= page_num:
                        best_entry = entry
                    else:
                        break
                also_on_page = []

            if best_entry:
                # V5.0: Use full path for better identification
                full_path = build_full_path(best_entry)
                structure_index[page_num] = {
                    "level": best_entry["level"],
                    "path": full_path,  # Use full hierarchical path
                    "short_path": best_entry["path"],  # Keep short path for reference
                    "title": best_entry["title"],
                    "additional_sections": also_on_page,
                    "is_table": False,
                    "table_caption": ""
                }
            else:
                structure_index[page_num] = {"level": 0, "path": "", "title": "",
                                              "is_table": False, "table_caption": ""}

        # V5.0: Calculate end_page using merged section logic
        # Group consecutive pages with same short_path into sections
        section_ranges = []  # [(short_path, start_page, end_page, level, title)]
        sorted_pages = sorted(structure_index.keys())

        current_path = None
        current_start = None
        current_end = None
        current_level = 0
        current_title = ""

        for page_num in sorted_pages:
            s = structure_index[page_num]
            path = s.get("short_path", "")
            if not path:
                continue

            if path == current_path:
                # Same path, extend end_page
                current_end = page_num
            else:
                # Different path, save previous and start new
                if current_path:
                    section_ranges.append((current_path, current_start, current_end, current_level, current_title))
                current_path = path
                current_start = page_num
                current_end = page_num
                current_level = s.get("level", 0)
                current_title = s.get("title", "")

        # Save last section
        if current_path:
            section_ranges.append((current_path, current_start, current_end, current_level, current_title))

        # Apply end_page to all pages in each section
        for short_path, start_page, end_page, level, title in section_ranges:
            for pn in range(start_page, end_page + 1):
                if pn in structure_index:
                    structure_index[pn]["end_page"] = end_page
                    structure_index[pn]["section_start"] = start_page
                    structure_index[pn]["section_end"] = end_page

        # FIX: Build explicit section list from the ordered TOC entries.
        # The page-keyed structure_index above can only hold ONE section per page,
        # so same-page sections (datasheet style: 1.2.4 / 1.2.5 both on p12) were
        # silently dropped from the DB. Sections are derived directly from the
        # entry sequence instead:
        #   start_page = entry's own page
        #   end_page   = page of the next entry at the same or higher level
        #                (allows 1-page overlap so content flowing onto the next
        #                page — e.g. NPU bullets at the top of p13 — stays covered)
        explicit_sections = []
        for i, entry in enumerate(toc_entries):
            lvl = entry["level"]
            start = entry["page_num"]
            end = max_page
            for nxt in toc_entries[i + 1:]:
                if nxt["level"] <= lvl:
                    nxt_page = nxt["page_num"]
                    end = nxt_page if nxt_page > start else start
                    break
            end = max(start, min(end, max_page))
            explicit_sections.append({
                "short_path": entry["path"],
                "full_path": build_full_path(entry),
                "title": entry["title"],
                "level": lvl,
                "start_page": start,
                "end_page": end,
            })

        return structure_index, explicit_sections

    def _extrapolate_structure_to_all_pages(self, structure_index: dict[int, dict],
                                             page_results: dict[int, dict]) -> dict[int, dict]:
        """Extrapolate structure from bookmark-covered pages to all pages.

        For pages without explicit bookmarks, use the nearest preceding bookmark's structure.
        """
        if not structure_index or not page_results:
            return structure_index

        max_page = max(page_results.keys())

        # Sort pages that have structure
        structured_pages = sorted(structure_index.keys())
        if not structured_pages:
            return structure_index

        # For each page without structure, find nearest preceding structured page
        for page_num in range(1, max_page + 1):
            if page_num not in structure_index:
                # Find nearest preceding page with structure
                prev_structured = None
                for sp in structured_pages:
                    if sp < page_num:
                        prev_structured = sp
                    else:
                        break

                if prev_structured:
                    structure_index[page_num] = {
                        "level": structure_index[prev_structured]["level"],
                        "path": structure_index[prev_structured]["path"],
                        "title": structure_index[prev_structured]["title"],
                        "is_table": False,
                        "table_caption": ""
                    }
                else:
                    # No preceding structure, use first available
                    first_page = structured_pages[0]
                    structure_index[page_num] = {
                        "level": structure_index[first_page]["level"],
                        "path": structure_index[first_page]["path"],
                        "title": structure_index[first_page]["title"],
                        "is_table": False,
                        "table_caption": ""
                    }

        return structure_index

    def _build_structure_from_text(self, doc_id: str, page_results: dict[int, dict]) -> dict[int, dict]:
        import re

        from .structure_text_rules import (
            build_repeated_lines,
            chapter_heading_title_is_valid,
            numeric_title_is_heading,
        )
        structure_index = {}
        current_path = ""
        current_level = 0
        section_start_pages = {}
        # FIX: record chapter titles for inferring missing parent chapters
        chapter_titles = {}  # chapter_num -> title
        # Extract chapter titles from TOC pages (if any)
        self._extract_chapter_titles_from_toc(page_results, chapter_titles)

        # Fix 2a: lines repeated verbatim on >= 3 pages (running headers,
        # cross-page table headers, footers) are never headings.
        repeated_lines = build_repeated_lines(page_results)

        for page_num in sorted(page_results.keys()):
            r = page_results[page_num]
            text = r.get("page_text", "")
            lines = text.split("\n")[:30]

            page_structure = {"level": current_level, "path": current_path,
                              "is_table": False, "table_caption": ""}

            for line_idx, line in enumerate(lines):
                line = line.strip()
                if not line:
                    continue
                if line in repeated_lines:
                    continue

                heading_match = re.match(r'^(#{1,6})\s+(.+)', line)
                if heading_match:
                    level = len(heading_match.group(1))
                    title = heading_match.group(2).strip()
                    if level == 1:
                        current_path = title
                    elif level == 2:
                        current_path = f"{current_path.split('.')[0] if '.' in current_path else current_path}.{title}"
                    else:
                        current_path = f"{current_path}.{title}"
                    current_level = level
                    section_start_pages[current_path] = page_num
                    page_structure.update({"level": level, "path": current_path, "title": title})
                    break

                if not hasattr(self, "_numbered_heading_pattern"):
                    self._load_structure_vocabulary()
                cn_heading_match = (re.match(self._numbered_heading_pattern, line)
                                    if self._numbered_heading_pattern else None)
                if cn_heading_match:
                    cn_num_str = cn_heading_match.group(1)
                    cn_unit = cn_heading_match.group(2)
                    title = cn_heading_match.group(3).strip()
                    cn_num = self._heading_number_value(cn_num_str)
                    level = self._heading_level_for_unit(cn_unit)
                    path = f"{cn_num}.{cn_unit}.{title}"
                    current_path = path
                    current_level = level
                    section_start_pages[path] = page_num
                    page_structure.update({"level": level, "path": path, "title": title})
                    break

                # CJK documents number items as "<number>、<label>" (digit
                # followed by an ideographic comma), which the ASCII-space rule
                # below never matched — the whole appendix collapsed into one
                # coarse chapter and its subsections became unaddressable.
                num_heading_match = re.match(r'^(\d+(?:\.\d+)*)[\s、．.]{1,3}(.+)', line)
                if num_heading_match and len(num_heading_match.group(1)) <= 8:
                    path = num_heading_match.group(1)
                    title = num_heading_match.group(2).strip()
                    # Fix 3: reject numeric-fragment lines (table rows, year
                    # runs, page-header stitches) — see numeric_title_is_heading.
                    if not numeric_title_is_heading(path, title):
                        continue
                    level = path.count(".") + 1

                    # FIX: detect new top-level chapter number, infer parent chapter
                    top_num = path.split('.')[0]
                    if top_num.isdigit() and int(top_num) > 0:
                        chapter_num = int(top_num)
                        # If this is a new top-level number with no corresponding Chapter title, create virtual parent chapter
                        if chapter_num not in chapter_titles:
                            # Try to get title from TOC pages
                            parent_title = self._get_chapter_title_from_toc(page_results, chapter_num)
                            if parent_title:
                                chapter_titles[chapter_num] = parent_title
                            else:
                                chapter_titles[chapter_num] = f"Chapter {chapter_num}"

                    current_path = path
                    current_level = level
                    section_start_pages[path] = page_num
                    page_structure.update({"level": level, "path": current_path, "title": title})
                    break

                # FIX: add English chapter heading matching (e.g. "Chapter 1 Introduction")
                chapter_heading_match = re.match(r'^(Chapter|Section|Part)\s+(\d+|[A-Z])\s+(.+)', line, re.IGNORECASE)
                if chapter_heading_match:
                    unit = chapter_heading_match.group(1).capitalize()
                    num = chapter_heading_match.group(2)
                    title = chapter_heading_match.group(3).strip()
                    # Fix 2b: reject empty titles or titles that begin with
                    # Chapter/Section/Part again (page-header stitch lines
                    # like "Chapter 5 Chapter 5" — group(3) is the repeat).
                    if not chapter_heading_title_is_valid(title):
                        continue
                    level = 1 if unit == "Chapter" else 2 if unit == "Section" else 1
                    path = f"{unit} {num}"
                    current_path = path
                    current_level = level
                    section_start_pages[path] = page_num
                    # FIX: record Chapter title
                    if unit == "Chapter" and num.isdigit():
                        chapter_titles[int(num)] = title
                    page_structure.update({"level": level, "path": current_path, "title": title})
                    break

                # Standards put appendices outside the numbered clause tree
                # ("Annex A" .. "Annex T"). Without a branch here those pages
                # got no structure anchor, so a question about an annex matched
                # the table of contents instead of the annex body.
                #
                # "Annex H" alone is not enough evidence: interface tables list
                # several annexes in one cell ("Annex M / Annex N"). A real
                # heading is followed by its (normative) or (informative)
                # marker, inline or on one of the next two lines.
                annex_match = re.match(r'^Annex\s+([A-Z])\b\s*(?:\(([^)]*)\))?\s*(.*)$',
                                       line, re.IGNORECASE)
                if annex_match:
                    annex_letter = annex_match.group(1).upper()
                    inline_marker = (annex_match.group(2) or "").strip().lower()
                    annex_title = (annex_match.group(3) or "").strip()
                    annex_marker = inline_marker
                    for follow in lines[line_idx + 1:line_idx + 3]:
                        follow = follow.strip()
                        if not follow:
                            continue
                        bare = follow.strip("()（） ").lower()
                        if bare in ("normative", "informative"):
                            annex_marker = annex_marker or bare
                            continue
                        if not annex_title:
                            annex_title = follow
                    if "normative" not in annex_marker and "informative" not in annex_marker:
                        continue
                    path = f"Annex {annex_letter}"
                    current_path = path
                    current_level = 1
                    section_start_pages[path] = page_num
                    page_structure.update({"level": 1, "path": path,
                                           "title": annex_title or path})
                    break


                # Empty patterns mean the pack declares none: skip the check
                # rather than letting "" match every line.
                if not hasattr(self, "_table_marker_pattern"):
                    self._load_structure_vocabulary()
                table_match = (re.search(self._table_marker_pattern, line)
                               if self._table_marker_pattern else None)
                if table_match:
                    page_structure["is_table"] = True
                    caption_match = (re.search(self._table_caption_pattern, line)
                                     if self._table_caption_pattern else None)
                    if caption_match:
                        page_structure["table_caption"] = caption_match.group(1).strip()

            structure_index[page_num] = page_structure

        # FIX: fill parent chapter info for pages without titles
        self._fill_parent_chapters(structure_index, chapter_titles, page_results)

        sorted_pages = sorted(structure_index.keys())
        for i, page_num in enumerate(sorted_pages):
            path = structure_index[page_num].get("path", "")
            if path in section_start_pages:
                end_page = page_num
                for next_page in sorted_pages[i+1:]:
                    next_path = structure_index[next_page].get("path", "")
                    if next_path != path and next_path.startswith(path + "."):
                        continue
                    if next_path != path:
                        end_page = next_page - 1
                        break
                else:
                    end_page = max(sorted_pages)
                structure_index[page_num]["end_page"] = end_page

        return structure_index

    def _extract_chapter_titles_from_toc(self, page_results: dict[int, dict], chapter_titles: dict):
        """Extract chapter titles from TOC pages"""
        import re

        from .structure_text_rules import chapter_heading_title_is_valid
        for page_num, r in page_results.items():
            text = r.get("page_text", "")
            if not text:
                continue
            lines = text.split("\n")
            for line in lines:
                line = line.strip()
                # FIX: match "Chapter X Title" format (TOC page)
                match = re.match(r'^(Chapter|Section|Part)\s+(\d+)\s+(.+)', line, re.IGNORECASE)
                if match:
                    num = int(match.group(2))
                    title = match.group(3).strip()
                    # Reject page-header stitch lines ("Chapter 5 Chapter 5
                    # 128"): a recorded title that itself begins with
                    # Chapter/Section/Part would later be double-prefixed by
                    # _fill_parent_chapters into "Chapter 5 Chapter 5".
                    if not chapter_heading_title_is_valid(title):
                        continue
                    # Clean page numbers and dots from titles
                    title = re.sub(r'\s+\d+$', '', title)  # Remove trailing numbers
                    title = re.sub(r'\.{2,}$', '', title)  # Remove trailing dots
                    title = title.strip()
                    if title and not title.startswith('.'):
                        chapter_titles[num] = title

    def _get_chapter_title_from_toc(self, page_results: dict[int, dict], chapter_num: int) -> str:
        """Find the title of a specific chapter from TOC pages"""
        import re
        for page_num, r in page_results.items():
            text = r.get("page_text", "")
            if not text:
                continue
            lines = text.split("\n")
            for line in lines:
                line = line.strip()
                match = re.match(rf'^Chapter\s+{chapter_num}\s+(.+?)\s+\.', line, re.IGNORECASE)
                if match:
                    return match.group(1).strip()
        return ""

    def _fill_parent_chapters(self, structure_index: dict[int, dict], chapter_titles: dict, page_results: dict[int, dict]):
        """Fill parent chapter info for pages without titles"""
        import re
        current_chapter = None
        for page_num in sorted(structure_index.keys()):
            s = structure_index[page_num]
            if s.get("title"):
                # Check if it's a Chapter title
                path = s.get("path", "")
                if path.startswith("Chapter "):
                    current_chapter = path
                elif re.match(r'^\d+\.\d+', path):
                    # Numbered heading, infer parent chapter
                    top_num = path.split('.')[0]
                    if top_num.isdigit():
                        chapter_num = int(top_num)
                        if chapter_num in chapter_titles:
                            from .structure_text_rules import compose_parent_chapter
                            current_chapter = compose_parent_chapter(chapter_num, chapter_titles[chapter_num])
                continue

            # If current page has no title but has a parent chapter, fill parent chapter info
            if current_chapter and not s.get("title"):
                s["path"] = current_chapter
                s["title"] = current_chapter
                s["level"] = 1


    def _save_structure_index_to_db(self, doc_id: str, structure_index: dict[int, dict],
                                     page_results: dict[int, dict] | None = None,
                                     tenant_id: str = None,
                                     explicit_sections: list[dict] | None = None):
        """
        Save structure index to database.
        V5.0: Merge adjacent pages with same short_path to fix 1-page range issue.
        FIX: When explicit_sections is provided (TOC path), save it directly —
        the page-keyed grouping below cannot represent multiple sections that
        start on the same page (e.g. 1.2.4 / 1.2.5 both on p12).
        """
        tid = self._require_tenant(tenant_id)
        from core.db.tenant_db import get_tenant_metadata_db
        metadata_db = get_tenant_metadata_db(tid)

        # V5.0: Merge adjacent pages with same short_path
        # Step 1: Group consecutive pages by short_path
        if explicit_sections:
            merged_sections = [
                (s["short_path"], s["start_page"], s["end_page"],
                 s["level"], s["title"], s["full_path"])
                for s in explicit_sections
            ]
        else:
            merged_sections = []  # [(short_path, start_page, end_page, level, title, full_path)]
            sorted_pages = sorted(structure_index.keys())

            current_short_path = None
            current_start = None
            current_end = None
            current_level = 0
            current_title = ""
            current_full_path = ""

            for page_num in sorted_pages:
                s = structure_index[page_num]
                # Text-rules builds use "path" only (no "short_path"); TOC
                # builds provide both. Fall back so the merge never silently
                # drops every section (structure index saved empty).
                short_path = s.get("short_path") or s.get("path", "")
                if not short_path:
                    continue

                if short_path == current_short_path:
                    # Same path, extend end_page
                    current_end = page_num
                else:
                    # Different path, save previous and start new
                    if current_short_path:
                        merged_sections.append((current_short_path, current_start, current_end, current_level, current_title, current_full_path))
                    current_short_path = short_path
                    current_start = page_num
                    current_end = page_num
                    current_level = s.get("level", 0)
                    current_title = s.get("title", "")
                    current_full_path = s.get("path", "")

            # Save last section
            if current_short_path:
                merged_sections.append((current_short_path, current_start, current_end, current_level, current_title, current_full_path))

            # Fix 1: coverage invariant — every page must belong to at least
            # one section interval. Orphan pages (gaps left by junk headings
            # that truncated real sections) make those page ranges
            # unreachable by _retrieve_exact's page filter; merge them into
            # the nearest section (or create a coarse Document Body fallback
            # when nothing exists). Text-rules path only: TOC/bookmark
            # sections are authoritative and already cover the document, and
            # this release must not alter the bookmark path at all.
            from .structure_text_rules import ensure_page_coverage
            max_page = max(page_results.keys()) if page_results else max((s[2] for s in merged_sections), default=0)
            merged_sections = ensure_page_coverage(merged_sections, max_page)

        # Step 2: Collect page text for each merged section
        # V5.0 FIX: For the first page of each section, detect and remove previous section's tail
        path_pages = {}
        if explicit_sections and page_results:
            # Section-centric text collection: every section gathers text across
            # its own page range (siblings sharing a page each get the text from
            # their own title position onward).
            for s in explicit_sections:
                texts = []
                for pn in range(s["start_page"], s["end_page"] + 1):
                    r = page_results.get(pn)
                    if not r:
                        continue
                    text = r.get("page_text", "")
                    if not text:
                        continue
                    if pn == s["start_page"]:
                        title_pos = self._find_section_title_in_text(text, s["title"])
                        if title_pos > 0:
                            text = text[title_pos:]
                    texts.append((pn, text))
                path_pages[s["short_path"]] = texts
        elif page_results:
            # Sort pages by page_num
            sorted_pages = sorted(page_results.items(), key=lambda x: x[0])

            for i, (page_num, r) in enumerate(sorted_pages):
                s = structure_index.get(page_num, {})
                short_path = s.get("short_path", "")
                if not short_path:
                    continue

                text = r.get("page_text", "")
                if not text:
                    continue

                # V5.0 FIX: Check if this page contains previous section's tail
                # This happens when a new chapter starts mid-page
                if i > 0:
                    prev_page_num = sorted_pages[i-1][0]
                    prev_s = structure_index.get(prev_page_num, {})
                    prev_short_path = prev_s.get("short_path", "")

                    # If current page has a different short_path than previous page,
                    # check if current page contains previous section's content
                    if prev_short_path and prev_short_path != short_path:
                        # Look for current section title in the page text
                        current_title = s.get("title", "")
                        if current_title:
                            # Try to find the section title in the page text
                            # If found, only use content after the title
                            title_pos = self._find_section_title_in_text(text, current_title)
                            if title_pos > 0:
                                # Found title mid-page, use only content after title
                                text = text[title_pos:]
                                logger.debug(f"[STRUCTURE] Truncated page {page_num} for {short_path} at position {title_pos}")

                if short_path not in path_pages:
                    path_pages[short_path] = []
                path_pages[short_path].append((page_num, text))

        # Step 3: Save merged sections
        for short_path, start_page, end_page, level, title, full_path in merged_sections:
            if not short_path:
                continue

            # V5.0: section_type determined by level and generic patterns, not hardcoded language-specific keywords
            # "chapter" for L1, "section" for L2+, no language-specific hardcoding
            section_type = "chapter" if level == 1 else "section"

            parent_path = ".".join(short_path.split(".")[:-1]) if "." in short_path else ""
            keywords = self._extract_keywords_from_title(title)

            # V5.0: Generate summary from all pages in this section
            summary = title
            entities = ""
            try:
                pages_text = path_pages.get(short_path, [])
                if pages_text:
                    # Sort by page_num and join text
                    full_text = "\n".join([t for _, t in sorted(pages_text, key=lambda x: x[0])])
                    # Harvest identifier inventory from the FULL section text
                    # (before truncation) so instance-level queries (e.g. UART0)
                    # can match this chapter in the structure index.
                    if SECTION_ENTITY_HARVEST_ENABLED:
                        try:
                            from .entity_harvest import harvest_acronyms, harvest_section_entities
                            entities = harvest_section_entities(full_text)
                            # Also harvest acronym/alias pairs (e.g. NPU=Neural Process Unit)
                            # to make FTS searches by abbreviation match the full term.
                            acronyms = harvest_acronyms(self.model_client, full_text, title)
                            if acronyms:
                                entities = (entities + ", " + acronyms) if entities else acronyms
                        except Exception as ee:
                            logger.debug(f"[STRUCTURE] entity harvest failed {short_path}: {ee}")
                    # V5.0: Ensure minimum content length for LLM summary
                    if len(full_text) < 50:
                        summary = f"{title}: {full_text[:200]}"
                    else:
                        max_chars = 4000
                        if len(full_text) > max_chars:
                            full_text = full_text[:max_chars] + "..."
                        summary = self._generate_section_summary(title, full_text)
            except Exception as e:
                logger.warning(f"[STRUCTURE] Failed to generate section summary {short_path}: {e}")

            try:
                # V5.0: Use full_path as section_path for better identification
                metadata_db.save_structure_index(
                    doc_id=doc_id, section_path=full_path, section_title=title,
                    section_level=level, start_page=start_page,
                    end_page=end_page, section_type=section_type,
                    parent_path=parent_path, keywords=keywords, summary=summary,
                    entities=entities
                )
            except Exception as e:
                logger.warning(f"Failed to save structure index {doc_id} {short_path}: {e}")

    def _generate_section_summary(self, title: str, content: str) -> str:
        """
        Generate section summary using LLM for quality, fallback to text preview.
        V5.0: Use LLM to generate meaningful summary instead of raw text truncation.
        """
        if not content or len(content) < 50:
            return title

        # Limit content to avoid overly long prompt
        max_content = 2000
        if len(content) > max_content:
            content = content[:max_content] + "..."

        from ..plugins import get_generic_ingestion_prompts
        template = get_generic_ingestion_prompts().get("chapter_summary")
        prompt = (template.format(title=title, content=content) if template else
                  f"Summarize this chapter in 50-100 words.\n\n"
                  f"Chapter title: {title}\n\nChapter content:\n{content}\n\n"
                  "Output the summary only, in the same language as the content.")

        try:
            summary = self.model_client.generate(prompt, max_tokens=256, temperature=0.3)
            if summary and len(summary.strip()) > 10:
                return summary.strip()
        except Exception as e:
            logger.warning(f"[STRUCTURE] LLM summary generation failed for '{title}': {e}")

        # Fallback: text preview
        preview = content[:500].replace("\n", " ")
        if len(content) <= 500:
            return f"{title}: {preview}"
        end_preview = content[-300:].replace("\n", " ") if len(content) > 1000 else ""
        return f"{title} | Begin: {preview[:200]}... | End: {end_preview[:200]}..."

    def _generate_document_summary(self, doc_id: str, parsed_doc: Any,
                                     l2_results: list[dict]) -> str:
        """
        V5.0: Generate document-level summary for L2 retrieval.
        Uses LLM to summarize key chapters and their content.
        l2_results is a list of page result dicts, each with 'page_num' key.
        """
        # Build page_num -> result mapping
        page_map = {r.get("page_num", i): r for i, r in enumerate(l2_results)}

        # V5.0: Collect chapter info from structure_index (stored in page_results during _build_l2)
        # Since l2_results doesn't have chapter_info, we need to get it from the structure_index
        # which is built before l2_results. We'll use a fallback approach.

        # V5.0: Get structure info from the first page of each section
        # First, collect all unique sections from page_map
        sections = {}  # section_title -> {page_nums, text_preview}
        for page_num in sorted(page_map.keys()):
            r = page_map[page_num]
            # Get section title from page_summary or page_text
            section_title = r.get("section_title", "")
            if not section_title:
                # Try to extract from page_text first line
                text = r.get("page_text", "")
                if text:
                    first_line = text.split('\n')[0].strip()
                    if first_line and len(first_line) < 100:
                        section_title = first_line

            if section_title:
                if section_title not in sections:
                    sections[section_title] = {"pages": [], "texts": []}
                sections[section_title]["pages"].append(page_num)
                text = r.get("page_text", "")
                if text:
                    sections[section_title]["texts"].append(text[:300])

        # Build chapter summary text
        chapter_lines = []
        for section_title, info in list(sections.items())[:10]:  # Limit to 10 sections
            pages = info["pages"]
            if pages:
                page_range = f"p.{pages[0]}" if len(pages) == 1 else f"p.{pages[0]}-{pages[-1]}"
                chapter_lines.append(f"  {section_title} ({page_range})")

        if not chapter_lines:
            # Fallback: use first 5 pages text
            texts = []
            for page_num in sorted(page_map.keys())[:5]:
                text = page_map.get(page_num, {}).get("page_text", "")
                if text:
                    texts.append(text[:500])
            combined = "\n".join(texts)
            if len(combined) > 2000:
                combined = combined[:2000] + "..."
            return f"Document: {parsed_doc.filename}\n\nContent preview:\n{combined}"

        chapter_text = "\n".join(chapter_lines)

        # Build content preview from first page of each section
        content_previews = []
        for section_title, info in list(sections.items())[:5]:
            if info["texts"]:
                preview = info["texts"][0][:300]
                if preview:
                    content_previews.append(f"[{section_title}]\n{preview}")

        preview_text = "\n\n".join(content_previews)
        if len(preview_text) > 2000:
            preview_text = preview_text[:2000] + "..."

        from ..plugins import get_generic_ingestion_prompts
        template = get_generic_ingestion_prompts().get("document_summary")
        prompt = (template.format(filename=parsed_doc.filename,
                                  chapters=chapter_text,
                                  preview=preview_text) if template else
                  f"Summarize this document in 100-200 words.\n\n"
                  f"Document: {parsed_doc.filename}\n\nMain chapters:\n{chapter_text}\n\n"
                  f"Chapter content preview:\n{preview_text}\n\n"
                  "Output the summary only, in the same language as the content.")

        try:
            summary = self.model_client.generate(prompt, max_tokens=512, temperature=0.3)
            if summary and len(summary.strip()) > 20:
                return summary.strip()
        except Exception as e:
            logger.warning(f"[SUMMARY] LLM document summary generation failed: {e}")

        # Fallback
        return f"Document: {parsed_doc.filename}\n\nChapters:\n{chapter_text}"

    def _get_page_image_for_analysis(self, page, preprocessed) -> Image.Image | None:
        if preprocessed and preprocessed.page_image_path:
            try:
                return Image.open(preprocessed.page_image_path).convert('RGB')
            except Exception as e:
                logger.debug(f"Failed to load preprocessed image: {e}")
        if hasattr(page, 'page_image') and page.page_image:
            return page.page_image.convert('RGB')
        return None

    def _extract_formulas(self, layout_result, doc_id: str) -> list[dict]:
        formulas = []
        for elem in layout_result.elements:
            if elem.element_type == "formula":
                formula_id = f"{doc_id}_p{layout_result.page_num}_f{len(formulas)}"
                if elem.source == "image" and hasattr(elem, 'image_path'):
                    rec_result = self.formula_recognizer.recognize(elem.image_path, formula_id)
                    formulas.append({
                        "id": formula_id,
                        "latex": rec_result.get("latex", ""),
                        "confidence": rec_result.get("confidence", 0.0),
                        "image_path": elem.image_path
                    })
                else:
                    formulas.append({
                        "id": formula_id,
                        "latex": str(elem.content),
                        "confidence": 0.5,
                        "image_path": ""
                    })
        return formulas


    def _process_section_chunks(self, pages, section_path, section_title,
                                 chunk_size, chunk_overlap, chunk_items):
        """Process a section's page list, generate chunks respecting section boundaries.

        Strategy: Within the same section, merge adjacent pages as long as total
        stays within max_chunk_size. Only split when:
        1. A single page exceeds max_chunk_size (rare)
        2. Accumulated pages exceed max_chunk_size

        This preserves section coherence while respecting embedding model limits.
        """
        if not pages:
            return

        # Use max_chunk_size as the hard limit for section merging.
        # max_chunk_chars already accounts for both the context window and
        # the declared physical batch (OPENLAD_EMB_MAX_INPUT_TOKENS), so the
        # clamp keeps every merged chunk embeddable on small-batch deployments.
        max_chunk_size = min(chunk_size, settings.EMBEDDING_CONFIG.get("max_chunk_chars", chunk_size * 3))

        chunks_with_pages = []  # [(chunk_text, [(page_id, page_num)], primary_page_id)]

        current_chunk = ""
        current_pages = []

        for page_id, page_num, raw_text in pages:
            text = raw_text.strip()
            if not text:
                continue

            # If single page exceeds max_chunk_size, we must split it
            # Save current chunk first, then handle oversized page
            if len(text) > max_chunk_size:
                if current_chunk:
                    primary_page = current_pages[0] if current_pages else (page_id, page_num)
                    chunks_with_pages.append((current_chunk, current_pages, primary_page[0], primary_page[1]))
                    current_chunk = ""
                    current_pages = []
                # Split oversized page immediately using simple chunking
                sub_chunks = self.parser._simple_chunk(text, chunk_size=max_chunk_size, overlap=chunk_overlap)
                for sc in sub_chunks:
                    sc = sc.strip()
                    if sc:
                        chunks_with_pages.append((sc, [(page_id, page_num)], page_id, page_num))
                continue

            if current_chunk:
                # Within same section: merge if under max_chunk_size
                if len(current_chunk) + len(text) + 1 <= max_chunk_size:
                    current_chunk += "\n" + text
                    current_pages.append((page_id, page_num))
                else:
                    # Exceeds limit: save current and start new
                    primary_page = current_pages[0] if current_pages else (page_id, page_num)
                    chunks_with_pages.append((current_chunk, current_pages, primary_page[0], primary_page[1]))
                    current_chunk = text
                    current_pages = [(page_id, page_num)]
            else:
                current_chunk = text
                current_pages = [(page_id, page_num)]

        if current_chunk:
            primary_page = current_pages[0] if current_pages else (pages[0][0], pages[0][1])
            chunks_with_pages.append((current_chunk, current_pages, primary_page[0], primary_page[1]))

        # Only split if a single chunk exceeds max_chunk_size significantly
        final_chunks = []
        for chunk_text, span_pages, primary_id, primary_num in chunks_with_pages:
            if len(chunk_text) > max_chunk_size * 1.2:
                # Only split oversized chunks, try structure first
                sub_chunks = self.parser._chunk_by_structure(chunk_text, max_chunk_size=max_chunk_size)
                if len(sub_chunks) <= 1:
                    sub_chunks = self.parser._simple_chunk(chunk_text, chunk_size=max_chunk_size, overlap=chunk_overlap)
                for sc in sub_chunks:
                    sc = sc.strip()
                    if sc:
                        final_chunks.append((sc, primary_id, primary_num))
            else:
                final_chunks.append((chunk_text, primary_id, primary_num))

        # Merge adjacent small chunks (within same section, under max_chunk_size)
        merged = []
        for chunk_text, primary_id, primary_num in final_chunks:
            if merged and len(merged[-1][0]) + len(chunk_text) + 1 <= max_chunk_size:
                merged[-1] = (merged[-1][0] + "\n" + chunk_text, merged[-1][1], merged[-1][2])
            else:
                merged.append((chunk_text, primary_id, primary_num))

        # Add to chunk_items
        for chunk_idx, (chunk_text, primary_id, primary_num) in enumerate(merged):
            chunk_items.append((
                primary_id, primary_num, chunk_idx,
                section_path, section_title, chunk_text
            ))

    def _build_embeddings(self, doc_id: str, l2_results: list[dict], tid: str):
        """Build L2 chunk-level vector embeddings
FIX: aggregate text across pages by section before chunking to avoid scattering consecutive sections
FIX2: batch embedding + limit chunk count
FIX3: dynamically adjust per-section chunk limit

Returns a list of human-readable ingest warnings (empty when every chunk
embedded cleanly) — callers persist them as document-level ingest_warnings.
        """
        warnings: list[str] = []
        metadata_db, vector_db = self._get_dbs(tid)
        emb = settings.EMBEDDING_CONFIG
        MAX_CHUNKS_PER_DOC = emb["max_chunks_per_doc"]
        BATCH_SIZE = emb["batch_size"]
        CHUNK_SIZE = emb["chunk_size"]
        CHUNK_OVERLAP = max(40, CHUNK_SIZE // 10)

        try:
            pages = metadata_db.get_document_pages(doc_id)
            if not pages:
                return

            # Step 1: process pages individually, merge adjacent small pages within the same section
            chunk_items = []
            current_section = ""
            current_section_title = ""  # FIX: save current section title
            current_pages = []  # [(page_id, page_num, raw_text)]

            for page in sorted(pages, key=lambda p: p["page_num"]):
                raw_text = page.get("raw_text", "")
                if not raw_text or len(raw_text.strip()) < 10:
                    continue
                section_path = page.get("section_path", "") or ""
                section_title = page.get("section_title", "") or ""

                # If section changes or current accumulation is too large, process previous first
                if current_section and current_section != section_path:
                    # Process previous section - using saved current_section_title
                    self._process_section_chunks(
                        current_pages, current_section, current_section_title,
                        CHUNK_SIZE, CHUNK_OVERLAP, chunk_items
                    )
                    current_pages = []

                current_section = section_path
                current_section_title = section_title  # FIX: update current section title
                current_pages.append((page["id"], page["page_num"], raw_text))

                # If accumulated content exceeds threshold, process immediately (avoid oversized single section)
                total_len = sum(len(p[2]) for p in current_pages)
                if total_len > CHUNK_SIZE * 2:
                    self._process_section_chunks(
                        current_pages, current_section, current_section_title,
                        CHUNK_SIZE, CHUNK_OVERLAP, chunk_items
                    )
                    current_pages = []

            # Process last section
            if current_pages:
                self._process_section_chunks(
                    current_pages, current_section, current_section_title,
                    CHUNK_SIZE, CHUNK_OVERLAP, chunk_items
                )


            # Step 3: truncate by total document chunk count
            if len(chunk_items) > MAX_CHUNKS_PER_DOC:
                original_count = len(chunk_items)
                dropped_count = original_count - MAX_CHUNKS_PER_DOC
                logger.warning(
                    f"[EMBED] Document {doc_id} original chunks={original_count}, "
                    f"truncated to {MAX_CHUNKS_PER_DOC}"
                )
                # Truncation happens before the FTS/vector writes, so the tail
                # of the document is permanently unretrievable. That is lost
                # content, not a routine cap: surface it through the same
                # content-warning channel as skipped pages/chunks so the
                # document is stored degraded instead of verified.
                warnings.append(
                    f"document truncated at max_chunks_per_doc={MAX_CHUNKS_PER_DOC}: "
                    f"dropped {dropped_count}/{original_count} chunks; text beyond "
                    f"chunk {MAX_CHUNKS_PER_DOC} is not indexed and cannot be retrieved"
                )
                chunk_items = chunk_items[:MAX_CHUNKS_PER_DOC]

            # Step 4: batch embedding and store
            total_stored = 0
            fail_counts = {"rejected": 0, "timeout": 0, "other": 0, "store": 0}
            for batch_start in range(0, len(chunk_items), BATCH_SIZE):
                batch = chunk_items[batch_start:batch_start + BATCH_SIZE]
                texts = [item[5] for item in batch]

                embeddings = None
                batch_fail_kind = "other"
                for attempt in range(3):
                    try:
                        embeddings = self.model_client.embed_batch(texts)
                        break
                    except Exception as e:
                        batch_fail_kind = getattr(e, "kind", "other")
                        if batch_fail_kind == "rejected":
                            # Deterministic rejection (e.g. input exceeds the
                            # server physical batch): retrying the identical
                            # payload can never succeed — fail fast instead.
                            logger.error(f"[EMBED] Batch embedding rejected, not retrying: {e}")
                            break
                        if attempt < 2:
                            time.sleep(2 ** attempt)
                            logger.warning(f"[EMBED] Batch embedding retry {attempt+1}/3: {e}")
                        else:
                            logger.error(f"[EMBED] Batch embedding final failure: {e}")

                if not embeddings or len(embeddings) != len(batch):
                    fail_counts[batch_fail_kind] += len(batch)
                    logger.warning(f"[EMBED] Batch {batch_start}-{batch_start+len(batch)} embedding failed, skipping")
                    continue

                # The embeddings are already in hand for the whole batch, so write
                # them in two transactions instead of two per chunk: one connection
                # and one fsync per chunk was the ingestion bottleneck on large
                # documents. On failure, fall back to the per-chunk path so one bad
                # row cannot cost the batch, keeping the per-chunk failure counts.
                stored_rows = [
                    {"doc_id": doc_id, "page_id": page_id, "page_num": page_num,
                     "chunk_idx": chunk_idx, "section_path": section_path,
                     "section_title": section_title, "chunk_text": chunk_text,
                     "chunk_text_preview": chunk_text[:200], "embedding": emb}
                    for (page_id, page_num, chunk_idx, section_path, section_title,
                         chunk_text), emb in zip(batch, embeddings)
                ]
                try:
                    vector_db.store_l2_chunks(stored_rows)
                    metadata_db.save_chunks(stored_rows)
                    total_stored += len(stored_rows)
                except Exception as e:
                    logger.warning(f"[EMBED] Batch store failed, retrying per chunk: {e}")
                    for row in stored_rows:
                        try:
                            vector_db.store_l2_chunk(
                                page_id=row["page_id"], chunk_idx=row["chunk_idx"],
                                doc_id=row["doc_id"], embedding=row["embedding"],
                                chunk_text_preview=row["chunk_text_preview"],
                                chunk_text=row["chunk_text"])
                            metadata_db.save_chunk(
                                doc_id=row["doc_id"], page_id=row["page_id"],
                                page_num=row["page_num"], chunk_idx=row["chunk_idx"],
                                section_path=row["section_path"],
                                section_title=row["section_title"],
                                chunk_text=row["chunk_text"])
                            total_stored += 1
                        except Exception as row_error:
                            fail_counts["store"] += 1
                            logger.warning(
                                f"[EMBED] store chunk failed page={row['page_id']} "
                                f"idx={row['chunk_idx']}: {row_error}")

            # Always report the outcome — a document that lost chunks must be
            # loudly visible, not "successfully stored 32" with 272 silently gone.
            if total_stored == len(chunk_items):
                logger.info(
                    f"[EMBED] Document {doc_id}: "
                    f"{len(chunk_items)} chunks, successfully stored {total_stored}"
                )
            else:
                lost = len(chunk_items) - total_stored
                buckets = ", ".join(f"{k}={v}" for k, v in fail_counts.items() if v)
                logger.error(
                    f"[EMBED] Document {doc_id}: {len(chunk_items)} chunks, "
                    f"stored {total_stored}, LOST {lost} ({buckets}) — "
                    f"document ingested INCOMPLETE; check embedding service limits "
                    f"(OPENLAD_EMB_MAX_INPUT_TOKENS vs llama-server --batch-size)"
                )
                warnings.append(
                    f"{lost}/{len(chunk_items)} chunks not embedded ({buckets})"
                )
        except Exception as e:
            # Wholesale failure (page fetch, chunking, or an error class the
            # per-batch retry layer does not classify): no chunk-accounting
            # warning was appended, but the document may now hold zero
            # vectors. Surface it so build_index marks the document degraded
            # instead of verified — silent hollow ingestion is the worst
            # possible outcome for a knowledge base.
            logger.error(f"Failed to build embeddings: {e}")
            warnings.append(f"embedding pipeline failed: {e}")
        return warnings

    def _get_content_sample_for_doc(self, doc_id: str, parsed_doc: ParsedDocument) -> str:
        return self._get_content_sample_from_pages(parsed_doc.pages)

    def _compute_file_hash(self, file_path: str) -> str:
        hash_md5 = hashlib.md5()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                hash_md5.update(chunk)
        return hash_md5.hexdigest()

    def _generate_doc_id(self, parsed_doc: ParsedDocument) -> str:
        content = f"{parsed_doc.filename}:{parsed_doc.file_size}:{parsed_doc.total_pages}"
        for i, page in enumerate(parsed_doc.pages[:3]):
            content += f":{page.raw_text[:500]}"
        return hashlib.md5(content.encode()).hexdigest()

    @staticmethod
    def _ingest_warning_metadata(content_warnings: list | None,
                                 config_warnings: list | None) -> tuple[str, dict]:
        """Build the document status + warning metadata from categorised warnings.

        Only content warnings degrade a document; config/declaration warnings are
        kept in a separate category so retrieval never narrates a routing notice
        as missing content.
        """
        content = list(content_warnings or [])
        config = list(config_warnings or [])
        status = "degraded" if content else "verified"
        metadata: dict = {}
        if content:
            metadata["ingest_warnings"] = content
        categories = {}
        if content:
            categories["content"] = content
        if config:
            categories["config"] = config
        if categories:
            metadata["ingest_warning_categories"] = categories
        return status, metadata

    @staticmethod
    def _collect_ingest_warnings(embed_warnings: list | None, parsed_metadata: dict | None,
                                 page_loss_warnings: list | None = None,
                                 spec_fact_warnings: list | None = None) -> list:
        """Merge *content-affecting* ingest warnings.

        A non-empty result marks the document degraded so retrieval can flag an
        incomplete source: page losses, embedding losses, page-level visual
        transcription failures (OCR/VLM), structural parse failures, text-integrity
        losses, and fact-index skips. Declaration/config mismatches are excluded
        on purpose — they describe routing observability, not missing content, and
        are stored separately under ``metadata.classification`` /
        ``ingest_warning_categories``.
        """
        metadata = parsed_metadata or {}
        visual = list(metadata.get("visual_transcription_warnings") or [])
        # Structural parse failures (mid-document PDF crash, Excel/PPT parse
        # failure, MuPDF fallback recovery): the document is present but
        # incomplete, which is lost content in exactly the same sense.
        parse_warnings = list(metadata.get("parse_warnings") or [])
        # Text-integrity losses: a rotated repeated watermark that was detected
        # but could not be removed leaves the page's tokens shredded, which is
        # unreadable content in exactly the same sense -- and, unlike a missing
        # page, it is invisible in the stored text.
        text_integrity = list(metadata.get("text_integrity_warnings") or [])
        return (list(page_loss_warnings or []) + list(embed_warnings or []) + visual
                + parse_warnings + text_integrity + list(spec_fact_warnings or []))

    def _determine_text_source(self, preprocessed_pages: list) -> str:
        sources = [p.text_source for p in preprocessed_pages]
        if all(s == "direct_extract" for s in sources):
            return "direct_extract"
        elif all(s == "ocr" for s in sources):
            return "ocr"
        return "mixed"

    def _get_content_sample_from_pages(self, pages: list[ParsedPage]) -> str:
        sample = []
        current_chars = 0
        max_chars = settings.EMBEDDING_CONFIG["chunk_size"] * 5
        for page in pages:
            if current_chars + len(page.raw_text) > max_chars:
                remaining = max_chars - current_chars
                if remaining > 0:
                    sample.append(page.raw_text[:remaining])
                break
            sample.append(page.raw_text)
            current_chars += len(page.raw_text)
        return "\n".join(sample)

    def _generate_page_summary(self, text: str, page_num: int) -> str:
        if len(text) < 200:
            return text[:100] if text else f"Page {page_num}"
        sentences = text.split("。")
        summary = "。".join(sentences[:3])
        if len(summary) > 200:
            summary = summary[:200] + "..."
        return summary

    def _extract_entities(self, text: str, plugin=None) -> dict:
        """Extract entities based on industry plugin configuration"""
        import re
        entities = {}
        if not plugin or not hasattr(plugin, 'ingestion'):
            return entities
        skill = plugin.ingestion.get_skill_config()
        if not skill:
            return entities
        patterns = skill.get("entity_patterns", {})
        if not patterns:
            return entities
        for entity_type, pattern in patterns.items():
            try:
                matches = re.findall(pattern, text, re.IGNORECASE)
                if matches:
                    unique_matches = []
                    seen = set()
                    for m in matches:
                        key = m.lower() if isinstance(m, str) else str(m).lower()
                        if key not in seen:
                            seen.add(key)
                            unique_matches.append(m)
                    entities[entity_type] = unique_matches
            except re.error as e:
                logger.warning(f"Invalid entity pattern '{entity_type}': {e}")
        return entities

    def _find_section_title_in_text(self, text: str, title: str) -> int:
        """
        Find the position of section title in page text.
        Returns the position after the title, or 0 if not found.

        V5.0: Used to detect when a new chapter starts mid-page,
        so we can exclude previous section's content from current section's summary.
        """
        if not text or not title:
            return 0

        import re

        # Try exact match first
        title.lower()
        text.lower()

        # Look for title with various formats:
        # 1. "1.2.7 Video CODEC" (numbered prefix + title)
        # 2. "Video CODEC" (title only)
        # 3. "Video CODEC\n" (title with newline)

        # Try to find with numbered prefix pattern
        num_match = re.match(r'^(\d+(?:\.\d+)*)\s+(.+)', title)
        if num_match:
            path = num_match.group(1)
            display_title = num_match.group(2).strip()

            # Search for "1.2.7 Video CODEC" or "Video CODEC" in text
            patterns = [
                rf'{re.escape(path)}\s+{re.escape(display_title)}',
                rf'{re.escape(display_title)}',
            ]
        else:
            patterns = [rf'{re.escape(title)}']

        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                # Return position after the matched title
                return match.end()

        return 0

    def _extract_keywords_from_title(self, title: str) -> str:
        """Extract pack-shaped keywords from a section title."""
        if not title:
            return ""
        return ", ".join(extract_keywords(title)[:5])

    def _extract_title(self, filename: str) -> str:
        """Extract document title from filename.

        Root cause fix: no longer extract title from LLM-generated summary.
        LLM summary format is completely uncontrollable (often starts with chapter titles,
        numbered lists, bold markers); extracting title from it causes boilerplate phrases
        like "Core content summary as follows" or "I. Financial Performance" to become
        document titles. filename is the only reliable title source.
        """
        filename_title = self._clean_filename_as_title(filename)
        if filename_title and not self._is_uuid_like(filename_title):
            return filename_title
        return filename

    def _is_uuid_like(self, text: str) -> bool:
        """Check if text looks like a UUID (combination of hex + hyphens + spaces)"""
        if not text:
            return False
        import re
        cleaned = text.replace(' ', '').replace('-', '')
        # UUID is typically 32 hex chars after removing hyphens
        if len(cleaned) == 32 and re.match(r'^[a-f0-9]+$', cleaned):
            return True
        # Or entirely hex/hyphens/spaces
        if re.match(r'^[a-f0-9\s\-]+$', text) and len(text) >= 30:
            return True
        return False

    def _clean_filename_as_title(self, filename: str) -> str:
        import re
        # FIX: UUID format includes hyphens
        name = re.sub(r'^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}_', '', filename)
        name = re.sub(r'\.(pdf|PDF|xlsx|xls|csv|pptx|ppt|docx|jpg|jpeg|png|bmp|md|txt|html)$', '', name)
        name = name.replace('_', ' ').replace('-', ' ')
        return name.strip() if name.strip() else filename


    def _derive_title(self, filename: str, summary: str, classification: dict,
                      explicit_title: str | None = None) -> str:
        """Title derivation chain (priority):

        1. explicit title (upload API param) — highest priority
        2. structured LLM extraction from L1 summary + filename
        3. filename-derived title (existing behavior, unchanged fallback)
        """
        derived = title_deriver.derive_title(
            self.model_client, filename, summary, classification, explicit_title)
        return derived or self._extract_title(filename)

    def release(self):
        self.preprocessor.release()
        self.formula_recognizer.release()
        logger.info("DocumentIndexBuilder resources released")
