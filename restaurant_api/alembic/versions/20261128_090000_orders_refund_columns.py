"""orders refund columns (refunded_at / refund_reason)

Backs ``POST /orders/{id}/refund`` (CLOSED → REFUNDED). Both columns are
nullable — only refunded orders carry them — so no backfill / server_default
is needed (and the SQLEnum NAME-vs-value pitfall does not apply: neither column
is an enum).

``order_payments.amount`` has no CHECK constraint (verified against the
initial schema), so the refund's negative reversal rows need no DDL change.

Revision ID: d5a1f3c8e207
Revises: c4e9b2d71a05
Create Date: 2026-11-28 09:00:00.000000+08:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d5a1f3c8e207"
down_revision: str | Sequence[str] | None = "c4e9b2d71a05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "orders",
        sa.Column("refunded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "orders",
        sa.Column("refund_reason", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("orders", "refund_reason")
    op.drop_column("orders", "refunded_at")
