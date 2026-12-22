"""every tenant has a monthly budget

Existing tenants without one get $10 (10_000_000 micro-USD); change with scripts/set_budget.py.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE tenants SET monthly_budget_micros = 10000000 WHERE monthly_budget_micros IS NULL"
    )
    with op.batch_alter_table("tenants") as batch:
        batch.alter_column("monthly_budget_micros", existing_type=sa.BigInteger(), nullable=False)


def downgrade() -> None:
    with op.batch_alter_table("tenants") as batch:
        batch.alter_column("monthly_budget_micros", existing_type=sa.BigInteger(), nullable=True)
