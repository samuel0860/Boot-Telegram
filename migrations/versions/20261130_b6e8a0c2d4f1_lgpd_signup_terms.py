"""LGPD: cadastro do cliente (telefone, CPF/CNPJ criptografado), aceite dos termos e pedido de exclusão

Revision ID: b6e8a0c2d4f1
Revises: a3d5f7b9c1e2
Create Date: 2026-11-30 14:00:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b6e8a0c2d4f1"
down_revision: str | None = "a3d5f7b9c1e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("accounts", sa.Column("phone", sa.String(20), nullable=True))
    op.add_column("accounts", sa.Column("document_kind", sa.String(4), nullable=True))
    op.add_column("accounts", sa.Column("document_enc", sa.Text(), nullable=True))
    op.add_column("accounts", sa.Column("document_hash", sa.String(64), nullable=True))
    op.add_column("accounts", sa.Column("deletion_requested_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_accounts_document_hash", "accounts", ["document_hash"])
    op.add_column("admin_users", sa.Column("terms_version", sa.String(20), nullable=True))
    op.add_column("admin_users", sa.Column("terms_accepted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("admin_users", sa.Column("terms_ip", sa.String(64), nullable=True))


def downgrade() -> None:
    for col in ("terms_ip", "terms_accepted_at", "terms_version"):
        op.drop_column("admin_users", col)
    op.drop_index("ix_accounts_document_hash", table_name="accounts")
    for col in ("deletion_requested_at", "document_hash", "document_enc", "document_kind", "phone"):
        op.drop_column("accounts", col)
