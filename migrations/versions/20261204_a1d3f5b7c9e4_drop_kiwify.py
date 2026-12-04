"""remove as colunas da Kiwify (cobrança agora é só pela InfinitePay)

Revision ID: a1d3f5b7c9e4
Revises: f0c2e4a6b8d3
Create Date: 2026-12-04 17:00:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a1d3f5b7c9e4"
down_revision: str | None = "f0c2e4a6b8d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_index("ix_accounts_kiwify_subscription_id", table_name="accounts")
    op.drop_column("accounts", "kiwify_order_id")
    op.drop_column("accounts", "kiwify_subscription_id")


def downgrade() -> None:
    op.add_column("accounts", sa.Column("kiwify_subscription_id", sa.String(80), nullable=True))
    op.add_column("accounts", sa.Column("kiwify_order_id", sa.String(80), nullable=True))
    op.create_index("ix_accounts_kiwify_subscription_id", "accounts", ["kiwify_subscription_id"])
