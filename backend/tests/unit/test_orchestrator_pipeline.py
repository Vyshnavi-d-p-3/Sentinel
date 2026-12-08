"""
Agentic 4-step pipeline — verifies that ReviewOrchestrator emits the structures
that persistence/cost ledger code depends on (per-step timings, per-step usage,
triage result), using the deterministic mock LLM gateway.
"""

from __future__ import annotations

import asyncio
import os

os.environ.setdefault("LLM_MOCK_MODE", "true")

from app.services.cost_guard import (  # noqa: E402
    CostGuard,
    CostGuardConfig,
    RepoLimits,
)
from app.services.orchestrator import ReviewOrchestrator  # noqa: E402

MULTI_FILE_DIFF = """diff --git a/src/auth.py b/src/auth.py
--- a/src/auth.py
+++ b/src/auth.py
@@ -10,3 +10,5 @@
 def login(user, password):
+    # placeholder
+    return user
diff --git a/src/db.py b/src/db.py
--- a/src/db.py
+++ b/src/db.py
@@ -5,2 +5,3 @@
 def query(name):
-    return db.execute(f"SELECT * FROM u WHERE n = '{name}'")
+    return db.execute("SELECT * FROM u WHERE n = %s", (name,))
"""


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_pipeline_runs_all_four_steps_and_records_per_step_telemetry():
    orch = ReviewOrchestrator()
    result, reason = _run(orch.review_pr(
        repo_id="unit-test",
        pr_number=1,
        raw_diff=MULTI_FILE_DIFF,
        pr_title="Multi-file mock",
    ))

    assert reason is None, reason
    assert result is not None

    # Triage produced one item per file.
    assert result.triage_result is not None
    assert result.triage_result["total_files"] == 2

    # Per-step timings keys.
    timings = result.pipeline_step_timings
    for key in ("triage_ms", "review_ms", "crossref_ms", "synthesis_ms"):
        assert key in timings, f"missing timing key: {key}"

    # Each per-file review + crossref + synthesis should produce a usage row.
    steps = [u.step for u in result.step_usages]
    assert "triage" in steps
    assert steps.count("review") >= 1
    assert "synthesis" in steps
    # Two files were reviewed → cross-ref step must have run.
    assert "crossref" in steps

    # Aggregated totals match per-step sums.
    assert result.input_tokens == sum(u.input_tokens for u in result.step_usages)
    assert result.output_tokens == sum(u.output_tokens for u in result.step_usages)
    assert result.total_tokens == result.input_tokens + result.output_tokens

    # Final ReviewOutput aggregates per-file comments.
    assert result.output.summary
    assert isinstance(result.output.review_focus_areas, list)
    assert isinstance(result.output.comments, list)


def test_pipeline_skips_crossref_when_only_one_file_reviewed():
    orch = ReviewOrchestrator()
    single_file_diff = """diff --git a/src/auth.py b/src/auth.py
--- a/src/auth.py
+++ b/src/auth.py
@@ -10,3 +10,4 @@
 def login(user, password):
+    return user
"""
    result, reason = _run(orch.review_pr(
        repo_id="unit-test",
        pr_number=2,
        raw_diff=single_file_diff,
        pr_title="Single file",
    ))
    assert reason is None
    assert result is not None
    steps = [u.step for u in result.step_usages]
    assert "crossref" not in steps
    assert result.pipeline_step_timings.get("crossref_ms") == 0


def test_pipeline_returns_skip_reason_for_empty_diff():
    orch = ReviewOrchestrator()
    result, reason = _run(orch.review_pr(
        repo_id="unit-test",
        pr_number=3,
        raw_diff="",
        pr_title="empty",
    ))
    assert result is None
    assert reason is not None


class TestPerRepoLimits:
    """
    Per-repo budgets are operator-editable from the dashboard, so the pipeline
    has to honour the limits it is handed rather than process-wide settings.
    """

    def test_tight_per_pr_cap_skips_the_review(self):
        orch = ReviewOrchestrator(cost_guard=CostGuard(CostGuardConfig()))
        result, reason = _run(orch.review_pr(
            repo_id="limits-1",
            pr_number=1,
            raw_diff=MULTI_FILE_DIFF,
            pr_title="t",
            limits=RepoLimits(daily_token_budget=100_000, per_pr_token_cap=1),
        ))
        assert result is None
        assert "cap" in (reason or "").lower()

    def test_generous_limits_allow_the_review(self):
        orch = ReviewOrchestrator(cost_guard=CostGuard(CostGuardConfig()))
        result, reason = _run(orch.review_pr(
            repo_id="limits-2",
            pr_number=1,
            raw_diff=MULTI_FILE_DIFF,
            pr_title="t",
            limits=RepoLimits(daily_token_budget=10_000_000, per_pr_token_cap=1_000_000),
        ))
        assert result is not None, reason

    def test_exhausted_daily_budget_skips_the_review(self):
        guard = CostGuard(CostGuardConfig())
        _run(guard.record_usage("limits-3", 9_999))
        orch = ReviewOrchestrator(cost_guard=guard)
        result, reason = _run(orch.review_pr(
            repo_id="limits-3",
            pr_number=1,
            raw_diff=MULTI_FILE_DIFF,
            pr_title="t",
            limits=RepoLimits(daily_token_budget=10_000, per_pr_token_cap=1_000_000),
        ))
        assert result is None
        assert "budget" in (reason or "").lower()
