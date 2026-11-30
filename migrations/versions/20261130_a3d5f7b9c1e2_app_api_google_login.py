"""app (API /api/v1): acessos por aparelho e Entrar com Google

Revision ID: a3d5f7b9c1e2
Revises: f2c8d4e6a1b3
Create Date: 2026-11-30 10:00:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a3d5f7b9c1e2"
down_revision: str | None = "f2c8d4e6a1b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("admin_users", sa.Column("google_sub", sa.String(64), nullable=True))
    op.add_column("admin_users", sa.Column("google_email", sa.String(255), nullable=True))
    op.create_unique_constraint("uq_admin_users_google_sub", "admin_users", ["google_sub"])
    op.create_table(
        "api_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("admin_user_id", sa.Integer(), sa.ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("device", sa.String(120), nullable=False, server_default="Aplicativo"),
        sa.Column("method", sa.String(16), nullable=False, server_default="senha"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.Column("last_ip", sa.String(64)),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_api_tokens_account_id", "api_tokens", ["account_id"])
    op.create_index("ix_api_tokens_admin_user_id", "api_tokens", ["admin_user_id"])


def downgrade() -> None:
    op.drop_table("api_tokens")
    op.drop_constraint("uq_admin_users_google_sub", "admin_users", type_="unique")
    op.drop_column("admin_users", "google_email")
    op.drop_column("admin_users", "google_sub")
