"""
Universal document classifier
Does not hardcode classification taxonomy; dynamically loaded from industry plugin system
"""
import logging

from ..models import get_model_client
from ..plugins import (
    get_generic_ingestion_prompts,
    get_generic_ingestion_rules,
    get_plugin_registry,
)

logger = logging.getLogger(__name__)

# Values that mean "this document could not be classified". They are normalized
# to None (SQL NULL) and never stored as a label: downstream consumers ROUTE on
# these fields (`category_level1 or industry_package_id or "general"` in the
# retrieval planner, `resolve_plugin_for_categories` for the extraction pack),
# so a placeholder string would be treated as a real category and would shadow
# the industry the caller declared on upload. The actual word list is pack data.
def _unknown_labels() -> set[str]:
    labels = get_generic_ingestion_rules().get("unknown_labels", [])
    return {str(label).lower() for label in labels if str(label).strip()}


class DocumentClassifier:
    """Universal document classifier

    Collects classification taxonomy from loaded industry plugins, auto-classifies with LLM.
    If no industry plugins, uses a minimal generic taxonomy.
    """

    def __init__(self):
        self.model_client = get_model_client()

    def _build_taxonomy_prompt(self) -> str:
        """Build the candidate list the LLM chooses from.

        Candidates are each pack's ROUTING KEYS — its taxonomy names plus its
        manifest ``category_mapping`` — i.e. exactly the strings
        ``resolve_plugin_for_categories`` can match. Deriving candidates from
        taxonomy.yaml alone tied the vocabulary to which pack happened to ship
        that file: a pack with a category_mapping but no loaded taxonomy was
        invisible to the classifier, so documents it handles got force-fitted
        into whatever taxonomy *was* loaded (measured: every semiconductor
        datasheet classified as a financial announcement, and then routed to
        the financial pack for fact extraction).
        """
        registry = get_plugin_registry()
        plugins = registry.list_plugins()
        labels = get_generic_ingestion_rules().get("classification_prompt_labels", {}) or {}
        title_label = labels.get("title", "")
        desc_label = labels.get("description", "")
        sub_label = labels.get("subcategory", "")
        subsub_label = labels.get("sub_subcategory", "")
        examples_label = labels.get("typical_examples", "")
        accepts_label = labels.get("also_accepts", "")

        lines = [title_label]
        for pid, info in plugins.items():
            taxonomy = info.get("taxonomy", {})
            mapping = [str(c).strip() for c in (info.get("categories") or []) if str(c).strip()]
            if not taxonomy and not mapping:
                continue
            l1 = taxonomy.get("level1") or info.get("name") or pid
            desc = taxonomy.get("description", "")
            lines.append(f"\n【{l1}】")
            if desc:
                lines.append(f"  {desc_label} {desc}")
            for l2_item in taxonomy.get("level2", []):
                if isinstance(l2_item, dict):
                    l2_name = l2_item.get("name", "")
                    l3_list = l2_item.get("level3", [])
                    examples = l2_item.get("examples", [])
                    lines.append(f"  {sub_label} {l2_name}")
                    if l3_list:
                        lines.append(f"    {subsub_label} {', '.join(l3_list)}")
                    if examples:
                        lines.append(f"    {examples_label} {', '.join(examples[:5])}")
                else:
                    lines.append(f"  {sub_label} {l2_item}")
            if mapping:
                lines.append(f"  {accepts_label} {', '.join(mapping)}")

        if len(lines) == 1:
            fallback_l1 = labels.get("fallback_level1", "")
            fallback_l2 = labels.get("fallback_level2", "")
            fallback_sub = labels.get("fallback_subcategory", "")
            if fallback_l1:
                lines.append(f"\n【{fallback_l1}】")
            if fallback_l2:
                lines.append(f"  {sub_label} {fallback_l2}")
            if fallback_sub:
                lines.append(f"\n【{subsub_label.strip(':： ')}】{fallback_sub}")

        not_fit = labels.get("not_fit_instruction", "")
        if not_fit:
            lines.append("\n" + not_fit)
        return "\n".join(lines)

    def classify(self, filename: str, title: str, content_sample: str,
                 plugin=None) -> dict[str, str]:
        """Three-level document classification.

        Directly calls the LLM; no content-related hardcoded rules in code. An
        industry plugin may supply its own classification prompt. A document the
        model cannot type is reported as unknown (all levels None) instead of
        being forced onto the closest category — the stored labels ROUTE
        downstream (industry pack selection, query-time category routing), so a
        forced label is a systematic misroute rather than a cosmetic mistake.
        """
        # If industry plugin provided, use its classification prompt first
        if plugin and hasattr(plugin, 'ingestion'):
            ingestion_prompts = plugin.ingestion.get_ingestion_prompts()
            classify_system = ingestion_prompts.get("classify_system", "")
            classify_user = ingestion_prompts.get("classify_user", "")
            if classify_system and classify_user:
                plugin_id = plugin.manifest.id if hasattr(plugin, 'manifest') else 'unknown'
                logger.info(f"[CLASSIFY] Using industry plugin classification prompt: {plugin_id}")
                # A pack's prompts are merged over the generic ones, so a template
                # may ask for placeholders this call does not supply. Render
                # defensively: a prompt that cannot be filled must degrade to the
                # generic classifier, not abort an ingestion that has already
                # spent its preprocessing.
                try:
                    user_prompt = classify_user.format(
                        filename=filename, title=title,
                        content_sample=content_sample[:3000])
                except (KeyError, IndexError, ValueError) as exc:
                    logger.warning(
                        f"[CLASSIFY] Industry prompt for {plugin_id} could not be "
                        f"rendered ({exc!r}); falling back to the generic classifier")
                    user_prompt = None
                # Industry plugin prompts typically include JSON format requirements; no additional generic format instructions appended
                if user_prompt is not None:
                    try:
                        result = self.model_client.generate_json(
                            f"{classify_system}\n\n{user_prompt}",
                            temperature=0.3, max_tokens=1024)
                        if result and isinstance(result, dict):
                            return self._normalize_classification(
                                result.get("category_level1"),
                                result.get("category_level2"),
                                result.get("category_level3"),
                                result.get("confidence", 0.5))
                    except Exception as e:
                        logger.warning(f"[CLASSIFY] Industry plugin classification failed, falling back to generic classifier: {e}")
                # On failure, continue with generic classifier

        # Generic classifier (auto mode or when no industry plugin specified)
        taxonomy_text = self._build_taxonomy_prompt()
        prompts = get_generic_ingestion_prompts()
        system_prompt = prompts.get("classify_system", "")
        classify_user = prompts.get("classify_user", "")
        if classify_user:
            prompt = f"{taxonomy_text}\n\n" + classify_user.format(
                filename=filename, title=title,
                content_sample=content_sample[:3000])
        else:
            prompt = f"{taxonomy_text}\n\nFilename: {filename}\nTitle: {title}\n" \
                     f"Content sample:\n{content_sample[:3000]}\n\n" \
                     'Return JSON: {"category_level1": "...", "category_level2": "...", ' \
                     '"category_level3": "...", "confidence": 0.0}'

        try:
            result = self.model_client.generate_json(prompt, system_prompt=system_prompt, temperature=0.3, max_tokens=1024)
            if result and isinstance(result, dict):
                l1 = result.get("category_level1", "")
                l2 = result.get("category_level2", "")
                l3 = result.get("category_level3", "")
                return self._normalize_classification(
                    l1, l2, l3, result.get("confidence", 0.5))
        except Exception as e:
            logger.error(f"Document classification failed: {e}")

        # No usable answer from the model: report unknown rather than guessing a
        # type. A wrong type is worse than no type — it selects the wrong
        # industry pack for extraction and is then stored as if verified.
        return self._normalize_classification(None, None, None, 0.0)

    def _normalize_classification(self, level1, level2, level3, confidence) -> dict:
        """Normalize a classifier answer to the stored shape.

        Unknown collapses to None (SQL NULL) — never the literal
        "Other"/"Unknown": downstream consumers route on these fields, so a
        placeholder is indistinguishable from a real category. Levels below a
        missing level are dropped rather than fabricated (the old code filled
        level3 with a filename-derived product code).
        """
        levels = [self._clean_label(value) for value in (level1, level2, level3)]
        try:
            score = float(confidence)
        except (TypeError, ValueError):
            score = 0.0
        top = levels[0]
        if top is None:
            # Confidence in "no answer" is meaningless, and a non-zero value here
            # could slip past the routing floor.
            return {"category_level1": None, "category_level2": None,
                    "category_level3": None, "confidence": 0.0, "unknown": True}
        level2 = levels[1]
        level3 = levels[2] if level2 is not None else None
        return {"category_level1": top, "category_level2": level2,
                "category_level3": level3, "confidence": score, "unknown": False}

    @staticmethod
    def _clean_label(value) -> str | None:
        """Return a usable label, or None when the model said 'not classifiable'."""
        text = str(value).strip() if value is not None else ""
        if not text or text.lower() in _unknown_labels():
            return None
        return text
