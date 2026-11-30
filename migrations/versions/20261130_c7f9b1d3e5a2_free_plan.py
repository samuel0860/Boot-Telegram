"""plano Grátis: contas novas começam nele; o antigo "start" vira "gratis"

Revision ID: c7f9b1d3e5a2
Revises: b6e8a0c2d4f1
Create Date: 2026-11-30 18:00:00

"""
from collections.abc import Sequence

from alembic import op

revision: str = "c7f9b1d3e5a2"
down_revision: str | None = "b6e8a0c2d4f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE accounts SET plan = 'gratis' WHERE plan = 'start'")
    op.alter_column("accounts", "plan", server_default="gratis")


def downgrade() -> None:
    op.alter_column("accounts", "plan", server_default="pro")
    op.execute("UPDATE accounts SET plan = 'start' WHERE plan = 'gratis'")
