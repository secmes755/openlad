"""Synthesis budgets must scale with the deployed per-slot context window."""
from core.config import _compute_synthesis_budgets, settings


def test_default_window_budgets_are_consistent():
    safe, overhead, budget = _compute_synthesis_budgets(32768)
    assert safe == 19558
    assert budget + overhead <= safe
    assert overhead <= 10000
    assert budget > 0


def test_larger_window_yields_larger_evidence_budget():
    safe_small, overhead_small, budget_small = _compute_synthesis_budgets(32768)
    safe_large, overhead_large, budget_large = _compute_synthesis_budgets(131072)
    assert safe_large > safe_small
    assert budget_large > budget_small
    assert budget_large + overhead_large <= safe_large
    assert overhead_large == 10000


def test_live_config_matches_the_computed_budget():
    cfg = settings.CONTEXT_CONFIG
    safe, overhead, budget = _compute_synthesis_budgets(cfg["llm_max_tokens"])
    assert (cfg["synthesis_safe_chars"],
            cfg["synthesis_prompt_overhead_chars"],
            cfg["synthesis_context_budget"]) == (safe, overhead, budget)


def test_very_small_window_never_produces_negative_budget():
    safe, overhead, budget = _compute_synthesis_budgets(4096)
    assert safe >= 0 and overhead >= 0 and budget >= 0
    assert budget + overhead <= safe
