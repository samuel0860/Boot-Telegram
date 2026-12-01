"""app: link do painel já logado (web_login_tokens) e Entrar com Apple (apple_sub)

Revision ID: d8a0c2e4f6b1
Revises: c7f9b1d3e5a2
Create Date: 2026-12-01 10:00:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8a0c2e4f6b1"
down_revision: str | None = "c7f9b1d3e5a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("admin_users", sa.Column("apple_sub", sa.String(255), nullable=True))
    op.add_column("admin_users", sa.Column("apple_email", sa.String(255), nullable=True))
    op.create_unique_constraint("uq_admin_users_apple_sub", "admin_users", ["apple_sub"])
    op.create_table(
        "web_login_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("admin_user_id", sa.Integer(), sa.ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("next_path", sa.String(500), nullable=False, server_default="/admin/"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)),
        sa.Column("ip", sa.String(64)),
    )
    op.create_index("ix_web_login_tokens_account_id", "web_login_tokens", ["account_id"])
    op.create_index("ix_web_login_tokens_admin_user_id", "web_login_tokens", ["admin_user_id"])


def downgrade() -> None:
    op.drop_table("web_login_tokens")
    op.drop_constraint("uq_admin_users_apple_sub", "admin_users", type_="unique")
    op.drop_column("admin_users", "apple_email")
    op.drop_column("admin_users", "apple_sub")
