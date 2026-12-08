"""
Webhook idempotency keyed by ``X-GitHub-Delivery``.

GitHub re-delivers on transient failure and guarantees the delivery id is unique
per delivery, so the id is the natural dedupe key.

The interface is a single ``claim()`` rather than a ``has_seen()`` / ``mark_seen()``
pair. Two calls leave a window in which two concurrent deliveries can both read
"not seen" and both run the pipeline; one atomic claim cannot.

``DeliveryCache`` is process-local and correct on a single worker.
``PostgresDeliveryStore`` claims by INSERT against a primary key, so across
replicas exactly one claim wins.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Protocol

logger = logging.getLogger(__name__)

DEFAULT_TTL_SEC = 24 * 3600


class DeliveryStore(Protocol):
    async def claim(self, delivery_id: str, event: str = "") -> bool:
        """Return True if this caller claimed the delivery, False if already claimed."""
        ...


class DeliveryCache:
    """Thread-safe TTL-LRU keyed on opaque delivery ids."""

    def __init__(self, max_entries: int = 4096, ttl_sec: int = DEFAULT_TTL_SEC) -> None:
        self._max = max_entries
        self._ttl = ttl_sec
        self._items: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    async def claim(self, delivery_id: str, event: str = "") -> bool:
        if not delivery_id:
            # No id to dedupe on: let it through rather than dropping the event.
            return True
        now = time.time()
        with self._lock:
            self._purge_expired(now)
            if delivery_id in self._items:
                return False
            self._items[delivery_id] = now
            self._items.move_to_end(delivery_id)
            while len(self._items) > self._max:
                self._items.popitem(last=False)
            return True

    def has_seen(self, delivery_id: str) -> bool:
        if not delivery_id:
            return False
        now = time.time()
        with self._lock:
            self._purge_expired(now)
            return self._items.get(delivery_id) is not None

    def mark_seen(self, delivery_id: str) -> None:
        if not delivery_id:
            return
        now = time.time()
        with self._lock:
            self._purge_expired(now)
            self._items[delivery_id] = now
            self._items.move_to_end(delivery_id)
            while len(self._items) > self._max:
                self._items.popitem(last=False)

    def _purge_expired(self, now: float) -> None:
        cutoff = now - self._ttl
        while self._items:
            _key, ts = next(iter(self._items.items()))
            if ts >= cutoff:
                break
            self._items.popitem(last=False)


class PostgresDeliveryStore:
    """
    Claim a delivery with one INSERT against the ``webhook_deliveries`` primary key.

    On a unique-violation the delivery was already claimed, by this worker or
    another, and the caller should acknowledge without re-running the pipeline.
    """

    def __init__(self, session_factory, fallback: DeliveryStore | None = None) -> None:
        self._session_factory = session_factory
        self._fallback = fallback or DeliveryCache()

    async def claim(self, delivery_id: str, event: str = "") -> bool:
        if not delivery_id:
            return True
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        from app.core.timeutil import utc_now_naive
        from app.models.database import WebhookDelivery

        stmt: Any = (
            pg_insert(WebhookDelivery)
            .values(delivery_id=delivery_id, event=event or None, created_at=utc_now_naive())
            .on_conflict_do_nothing(index_elements=["delivery_id"])
            .returning(WebhookDelivery.delivery_id)
        )
        try:
            async with self._session_factory() as session:
                result = await session.execute(stmt)
                claimed = result.scalar_one_or_none() is not None
                await session.commit()
                return claimed
        except Exception as exc:
            # If the database is unreachable, dedupe in-process rather than
            # dropping the delivery outright. Duplicate work is recoverable;
            # a silently discarded PR event is not.
            logger.warning("delivery claim failed for %s, falling back in-process: %s", delivery_id, exc)
            return await self._fallback.claim(delivery_id, event)


# Module-level singleton used when no database-backed store is configured.
delivery_cache = DeliveryCache()
