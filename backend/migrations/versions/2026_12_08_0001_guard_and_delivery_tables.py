"""Shared cost-guard and webhook-idempotency state.

Revision ID: 0002_guard_and_delivery
Revises: 0001_initial_schema
Create Date: 2026-12-08 00:00:00

Adds the two tables that let Sentinel run on more than one worker:

``guard_failures``     circuit-breaker events, previously a per-process deque, so
                       every replica trips the same breaker.
``webhook_deliveries`` claimed GitHub delivery ids, previously a per-process LRU,
                       so a retried delivery is not re-reviewed by another replica.

Daily token usage needs no new table: it is summed from ``cost_ledger``.
"""
from __future__ import annotations

from typing import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_guard_and_delivery"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "guard_failures",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("repo_id", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_guard_failures_repo_created", "guard_failures", ["repo_id", "created_at"]
    )

    op.create_table(
        "webhook_deliveries",
        sa.Column("delivery_id", sa.Text(), primary_key=True),
        sa.Column("event", sa.Text()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_webhook_deliveries_created", "webhook_deliveries", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_webhook_deliveries_created", table_name="webhook_deliveries")
    op.drop_table("webhook_deliveries")
    op.drop_index("ix_guard_failures_repo_created", table_name="guard_failures")
    op.drop_table("guard_failures")
