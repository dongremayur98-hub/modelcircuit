"""budgets, reservations, and cost on usage records

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tenants", sa.Column("monthly_budget_micros", sa.BigInteger()))
    op.add_column(
        "usage_records",
        sa.Column("cost_micros", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column(
        "usage_records",
        sa.Column("cost_is_estimate", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "budgets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("limit_micros", sa.BigInteger(), nullable=False),
        sa.Column("spent_micros", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("reserved_micros", sa.BigInteger(), nullable=False, server_default="0"),
        sa.UniqueConstraint("tenant_id", "period_start"),
        sa.CheckConstraint("limit_micros >= 0"),
        sa.CheckConstraint("spent_micros >= 0"),
        sa.CheckConstraint("reserved_micros >= 0"),
    )
    op.create_table(
        "budget_reservations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("budget_id", sa.Uuid(), sa.ForeignKey("budgets.id"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(128), nullable=False, unique=True),
        sa.Column("estimated_micros", sa.BigInteger(), nullable=False),
        sa.Column("actual_micros", sa.BigInteger()),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("settled_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("estimated_micros > 0"),
        sa.CheckConstraint("status IN ('active','settled','released','expired')"),
    )
    op.create_index("ix_budget_reservations_budget_id", "budget_reservations", ["budget_id"])
    op.create_index("ix_budget_reservations_expires_at", "budget_reservations", ["expires_at"])


def downgrade() -> None:
    op.drop_table("budget_reservations")
    op.drop_table("budgets")
    op.drop_column("usage_records", "cost_is_estimate")
    op.drop_column("usage_records", "cost_micros")
    op.drop_column("tenants", "monthly_budget_micros")
