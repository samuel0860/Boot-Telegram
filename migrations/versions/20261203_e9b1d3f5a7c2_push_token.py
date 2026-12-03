"""app: token de push (FCM) no acesso do aparelho

Revision ID: e9b1d3f5a7c2
Revises: d8a0c2e4f6b1
Create Date: 2026-12-03 12:00:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e9b1d3f5a7c2"
down_revision: str | None = "d8a0c2e4f6b1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("api_tokens", sa.Column("push_token", sa.String(512), nullable=True))
    op.add_column("api_tokens", sa.Column("push_platform", sa.String(8), nullable=True))
    op.create_index("ix_api_tokens_push_token", "api_tokens", ["push_token"])


def downgrade() -> None:
    op.drop_index("ix_api_tokens_push_token", table_name="api_tokens")
    op.drop_column("api_tokens", "push_platform")
    op.drop_column("api_tokens", "push_token")
