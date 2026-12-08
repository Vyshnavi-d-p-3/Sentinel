"""
Cost guard — budget enforcement and circuit breaker for LLM calls.

Three layers of protection:

1. Daily budget     — total tokens per repo, per UTC day.
2. Per-PR cap       — one PR cannot consume a disproportionate share.
3. Circuit breaker  — repeated pipeline failures stop further spend.

Two things matter for running this on more than one worker:

*The day boundary is derived, not scheduled.* Usage is keyed by UTC date, so the
budget rolls over on its own. An earlier version kept a single counter and relied
on a nightly ``reset_daily()`` call that nothing ever made, which turned the
"daily" budget into a since-process-start budget.

*The counters live behind a store.* ``InMemoryGuardStore`` is the default and is
correct for a single process. ``PostgresGuardStore`` reads the same
``cost_ledger`` rows the persistence layer already writes, so every replica sees
one shared total instead of each getting its own full budget.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Protocol

from app.config import settings
from app.core.timeutil import utc_now_naive

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CostGuardConfig:
    """Fallback limits, used when a repo has none of its own."""

    daily_token_budget: int = 100_000
    per_pr_token_cap: int = 20_000
    circuit_breaker_threshold: int = 3
    circuit_breaker_window_sec: int = 300

    @classmethod
    def from_settings(cls) -> CostGuardConfig:
        return cls(
            daily_token_budget=int(settings.daily_token_budget),
            per_pr_token_cap=int(settings.per_pr_token_cap),
            circuit_breaker_threshold=int(settings.circuit_breaker_threshold),
            circuit_breaker_window_sec=int(settings.circuit_breaker_window_sec),
        )


@dataclass(frozen=True)
class RepoLimits:
    """Per-repo overrides for the two token limits."""

    daily_token_budget: int
    per_pr_token_cap: int

    @classmethod
    def from_repo(cls, repo: object, fallback: CostGuardConfig) -> RepoLimits:
        """
        Read limits off a ``Repo`` row, falling back for anything unset.

        These columns are operator-editable from the dashboard, so a value of
        zero or ``None`` means "no override", not "no budget".
        """
        daily = getattr(repo, "daily_token_budget", None)
        per_pr = getattr(repo, "per_pr_token_cap", None)
        return cls(
            daily_token_budget=int(daily) if daily else fallback.daily_token_budget,
            per_pr_token_cap=int(per_pr) if per_pr else fallback.per_pr_token_cap,
        )


class GuardStore(Protocol):
    """Where the guard's counters live. Swappable so replicas can share them."""

    async def tokens_used_today(self, repo_id: str, day: date) -> int: ...

    async def record_usage(self, repo_id: str, day: date, tokens: int) -> None: ...

    async def record_failure(self, repo_id: str, at: datetime) -> None: ...

    async def failures_since(self, repo_id: str, cutoff: datetime) -> int: ...


@dataclass
class InMemoryGuardStore:
    """
    Process-local counters, keyed by ``(repo_id, utc_date)``.

    Correct for a single worker and for tests. With several workers each one
    gets its own view, so the effective spend is the limit times the worker
    count — use ``PostgresGuardStore`` there.
    """

    _usage: dict[tuple[str, date], int] = field(default_factory=dict)
    _failures: dict[str, deque[datetime]] = field(default_factory=dict)

    async def tokens_used_today(self, repo_id: str, day: date) -> int:
        return self._usage.get((repo_id, day), 0)

    async def record_usage(self, repo_id: str, day: date, tokens: int) -> None:
        key = (repo_id, day)
        self._usage[key] = self._usage.get(key, 0) + tokens
        # Keep only the current and previous day so a long-lived process does
        # not accumulate a key per repo per day forever.
        cutoff = day - timedelta(days=1)
        for stale in [k for k in self._usage if k[1] < cutoff]:
            del self._usage[stale]

    async def record_failure(self, repo_id: str, at: datetime) -> None:
        self._failures.setdefault(repo_id, deque()).append(at)

    async def failures_since(self, repo_id: str, cutoff: datetime) -> int:
        events = self._failures.get(repo_id)
        if not events:
            return 0
        while events and events[0] < cutoff:
            events.popleft()
        return len(events)


class PostgresGuardStore:
    """
    Shared counters backed by the database.

    Daily usage is summed from ``cost_ledger``, which the persistence layer
    already writes one row per pipeline step. That makes the ledger the single
    source of truth for spend rather than a second counter that can drift from
    it. ``record_usage`` is therefore a no-op here.

    One consequence worth knowing: a review's tokens only become visible to the
    guard once its ledger rows are committed, so reviews started inside the same
    moment can collectively overshoot the budget by about one review. The cap is
    a budget, not a hard transactional limit.
    """

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory

    async def tokens_used_today(self, repo_id: str, day: date) -> int:
        from sqlalchemy import func, select

        from app.models.database import CostLedger

        start = datetime(day.year, day.month, day.day)
        try:
            async with self._session_factory() as session:
                result = await session.execute(
                    select(
                        func.coalesce(
                            func.sum(CostLedger.input_tokens + CostLedger.output_tokens), 0
                        )
                    ).where(
                        CostLedger.repo_id == repo_id,
                        CostLedger.created_at >= start,
                    )
                )
                return int(result.scalar() or 0)
        except Exception as exc:
            # Fail open on a read error: refusing every review because the
            # ledger query failed would be a worse outage than overspending.
            logger.warning("guard: daily usage lookup failed for %s: %s", repo_id, exc)
            return 0

    async def record_usage(self, repo_id: str, day: date, tokens: int) -> None:
        return None

    async def record_failure(self, repo_id: str, at: datetime) -> None:
        from app.models.database import GuardFailure

        try:
            async with self._session_factory() as session:
                session.add(GuardFailure(repo_id=repo_id, created_at=at))
                await session.commit()
        except Exception as exc:
            logger.warning("guard: could not record failure for %s: %s", repo_id, exc)

    async def failures_since(self, repo_id: str, cutoff: datetime) -> int:
        from sqlalchemy import func, select

        from app.models.database import GuardFailure

        try:
            async with self._session_factory() as session:
                result = await session.execute(
                    select(func.count())
                    .select_from(GuardFailure)
                    .where(GuardFailure.repo_id == repo_id, GuardFailure.created_at >= cutoff)
                )
                return int(result.scalar() or 0)
        except Exception as exc:
            logger.warning("guard: failure lookup failed for %s: %s", repo_id, exc)
            return 0


class CostGuard:
    """
    Enforces cost limits on LLM usage.

    Usage::

        guard = CostGuard()
        allowed, reason = await guard.can_review(repo_id, estimated_tokens, limits)
        if not allowed:
            logger.warning("Review skipped: %s", reason)
            return
        ...
        await guard.record_usage(repo_id, actual_tokens)
    """

    def __init__(
        self,
        config: CostGuardConfig | None = None,
        store: GuardStore | None = None,
    ) -> None:
        self.config = config or CostGuardConfig()
        self.store: GuardStore = store or InMemoryGuardStore()

    def _limits(self, limits: RepoLimits | None) -> RepoLimits:
        return limits or RepoLimits(
            daily_token_budget=self.config.daily_token_budget,
            per_pr_token_cap=self.config.per_pr_token_cap,
        )

    async def can_review(
        self,
        repo_id: str,
        estimated_tokens: int,
        limits: RepoLimits | None = None,
    ) -> tuple[bool, str]:
        """Check all three guard layers. Returns ``(allowed, reason)``."""
        now = utc_now_naive()
        effective = self._limits(limits)

        cutoff = now - timedelta(seconds=self.config.circuit_breaker_window_sec)
        failures = await self.store.failures_since(repo_id, cutoff)
        if failures >= self.config.circuit_breaker_threshold:
            return False, "Circuit breaker open — too many recent failures"

        if estimated_tokens > effective.per_pr_token_cap:
            return False, (
                f"PR exceeds cap: {estimated_tokens} > {effective.per_pr_token_cap}"
            )

        used = await self.store.tokens_used_today(repo_id, now.date())
        if used + estimated_tokens > effective.daily_token_budget:
            return False, f"Daily budget exhausted: {used}/{effective.daily_token_budget}"

        return True, "ok"

    async def record_usage(self, repo_id: str, tokens: int) -> None:
        """Record tokens consumed after a successful review."""
        await self.store.record_usage(repo_id, utc_now_naive().date(), tokens)

    async def record_failure(self, repo_id: str = "") -> None:
        """Record a failed pipeline step for the circuit breaker."""
        await self.store.record_failure(repo_id, utc_now_naive())

    async def get_daily_usage(self, repo_id: str) -> int:
        return await self.store.tokens_used_today(repo_id, utc_now_naive().date())

    async def get_budget_remaining(self, repo_id: str, limits: RepoLimits | None = None) -> int:
        effective = self._limits(limits)
        used = await self.get_daily_usage(repo_id)
        return max(0, effective.daily_token_budget - used)
