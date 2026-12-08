"""Tests for the in-memory webhook delivery cache."""

from __future__ import annotations

import asyncio
import time

import pytest

from app.core.idempotency import DeliveryCache, PostgresDeliveryStore


def test_unseen_delivery_returns_false() -> None:
    cache = DeliveryCache()
    assert cache.has_seen("abc") is False


def test_mark_then_has_seen() -> None:
    cache = DeliveryCache()
    cache.mark_seen("abc")
    assert cache.has_seen("abc") is True
    assert cache.has_seen("xyz") is False


def test_empty_id_is_never_recorded() -> None:
    cache = DeliveryCache()
    cache.mark_seen("")
    assert cache.has_seen("") is False


def test_lru_eviction_when_capacity_exceeded() -> None:
    cache = DeliveryCache(max_entries=3)
    cache.mark_seen("a")
    cache.mark_seen("b")
    cache.mark_seen("c")
    cache.mark_seen("d")  # should evict "a" (oldest)

    assert cache.has_seen("a") is False
    assert cache.has_seen("b") is True
    assert cache.has_seen("c") is True
    assert cache.has_seen("d") is True


def test_ttl_expiry(monkeypatch) -> None:
    cache = DeliveryCache(ttl_sec=1)
    cache.mark_seen("a")
    assert cache.has_seen("a") is True

    # Fast-forward time past the TTL.
    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + 5)
    assert cache.has_seen("a") is False


class TestAtomicClaim:
    """
    ``claim`` replaces the has_seen/mark_seen pair.

    Two separate calls leave a window where concurrent deliveries both read
    "unseen" and both run the pipeline; a single claim cannot.
    """

    @pytest.mark.asyncio
    async def test_first_claim_wins_and_second_loses(self) -> None:
        cache = DeliveryCache()
        assert await cache.claim("d-1", "pull_request") is True
        assert await cache.claim("d-1", "pull_request") is False

    @pytest.mark.asyncio
    async def test_distinct_ids_are_independent(self) -> None:
        cache = DeliveryCache()
        assert await cache.claim("d-1") is True
        assert await cache.claim("d-2") is True

    @pytest.mark.asyncio
    async def test_missing_id_is_allowed_through(self) -> None:
        """No id means nothing to dedupe on; dropping the event would be worse."""
        cache = DeliveryCache()
        assert await cache.claim("") is True
        assert await cache.claim("") is True

    @pytest.mark.asyncio
    async def test_only_one_of_many_concurrent_claims_succeeds(self) -> None:
        cache = DeliveryCache()
        results = await asyncio.gather(*(cache.claim("same") for _ in range(25)))
        assert sum(results) == 1

    @pytest.mark.asyncio
    async def test_postgres_store_falls_back_when_database_is_down(self) -> None:
        """A database outage must not discard webhook deliveries."""

        def broken_session_factory():
            raise RuntimeError("database unreachable")

        store = PostgresDeliveryStore(broken_session_factory, fallback=DeliveryCache())
        assert await store.claim("d-9", "pull_request") is True
        assert await store.claim("d-9", "pull_request") is False
