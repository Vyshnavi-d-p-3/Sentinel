"""Tests for CostGuard — budget enforcement, day rollover, and circuit breaker."""

from datetime import date, datetime, timedelta

import pytest

from app.services.cost_guard import (
    CostGuard,
    CostGuardConfig,
    InMemoryGuardStore,
    RepoLimits,
)

CONFIG = CostGuardConfig(
    daily_token_budget=10_000,
    per_pr_token_cap=5_000,
    circuit_breaker_threshold=2,
    circuit_breaker_window_sec=10,
)


@pytest.fixture
def guard():
    return CostGuard(CONFIG)


class TestCostGuard:
    @pytest.mark.asyncio
    async def test_allows_within_budget(self, guard):
        ok, _reason = await guard.can_review("repo-1", 3000)
        assert ok is True

    @pytest.mark.asyncio
    async def test_blocks_over_daily_budget(self, guard):
        await guard.record_usage("repo-1", 8000)
        ok, reason = await guard.can_review("repo-1", 3000)
        assert ok is False
        assert "budget" in reason.lower()

    @pytest.mark.asyncio
    async def test_blocks_over_pr_cap(self, guard):
        ok, reason = await guard.can_review("repo-1", 6000)
        assert ok is False
        assert "cap" in reason.lower()

    @pytest.mark.asyncio
    async def test_budget_is_tracked_per_repo(self, guard):
        await guard.record_usage("repo-1", 9_500)
        ok, _ = await guard.can_review("repo-2", 3000)
        assert ok is True, "one repo exhausting its budget must not block another"

    @pytest.mark.asyncio
    async def test_circuit_breaker_opens(self, guard):
        await guard.record_failure("repo-1")
        await guard.record_failure("repo-1")
        ok, reason = await guard.can_review("repo-1", 100)
        assert ok is False
        assert "circuit" in reason.lower()

    @pytest.mark.asyncio
    async def test_circuit_breaker_is_per_repo(self, guard):
        await guard.record_failure("repo-1")
        await guard.record_failure("repo-1")
        ok, _ = await guard.can_review("repo-2", 100)
        assert ok is True

    @pytest.mark.asyncio
    async def test_circuit_breaker_closes_after_window(self, guard):
        store = guard.store
        stale = datetime.utcnow() - timedelta(seconds=CONFIG.circuit_breaker_window_sec + 5)
        await store.record_failure("repo-1", stale)
        await store.record_failure("repo-1", stale)
        ok, _ = await guard.can_review("repo-1", 100)
        assert ok is True, "failures older than the window must not keep the breaker open"

    @pytest.mark.asyncio
    async def test_budget_remaining(self, guard):
        await guard.record_usage("repo-1", 4000)
        assert await guard.get_budget_remaining("repo-1") == 6000

    @pytest.mark.asyncio
    async def test_usage_is_keyed_by_utc_day(self):
        """
        The daily budget must roll over on its own.

        An earlier implementation kept a single counter cleared by a
        ``reset_daily()`` call that nothing ever made, so the budget only reset
        when the process restarted.
        """
        store = InMemoryGuardStore()
        guard = CostGuard(CONFIG, store=store)
        yesterday = date.today() - timedelta(days=1)
        await store.record_usage("repo-1", yesterday, 9_999)

        ok, _ = await guard.can_review("repo-1", 5000)
        assert ok is True, "yesterday's spend must not count against today's budget"

    @pytest.mark.asyncio
    async def test_per_repo_limits_override_defaults(self, guard):
        tight = RepoLimits(daily_token_budget=1_000, per_pr_token_cap=500)
        ok, reason = await guard.can_review("repo-1", 2_000, tight)
        assert ok is False
        assert "cap" in reason.lower()

        generous = RepoLimits(daily_token_budget=100_000, per_pr_token_cap=50_000)
        ok, _ = await guard.can_review("repo-1", 20_000, generous)
        assert ok is True

    @pytest.mark.asyncio
    async def test_repo_limits_from_row_fall_back_when_unset(self):
        class Row:
            daily_token_budget = None
            per_pr_token_cap = 0

        limits = RepoLimits.from_repo(Row(), CONFIG)
        assert limits.daily_token_budget == CONFIG.daily_token_budget
        assert limits.per_pr_token_cap == CONFIG.per_pr_token_cap

    @pytest.mark.asyncio
    async def test_repo_limits_from_row_use_configured_values(self):
        class Row:
            daily_token_budget = 777
            per_pr_token_cap = 77

        limits = RepoLimits.from_repo(Row(), CONFIG)
        assert limits.daily_token_budget == 777
        assert limits.per_pr_token_cap == 77
