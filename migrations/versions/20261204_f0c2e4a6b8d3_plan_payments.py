"""cobrança de planos pela InfinitePay: pagamentos e aviso de plano vencido

Revision ID: f0c2e4a6b8d3
Revises: e9b1d3f5a7c2
Create Date: 2026-12-04 15:00:00

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f0c2e4a6b8d3"
down_revision: str | None = "e9b1d3f5a7c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("accounts", sa.Column("plan_expired_from", sa.String(32), nullable=True))
    op.add_column("accounts", sa.Column("plan_expired_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "plan_payments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("plan", sa.String(32), nullable=False),
        sa.Column("order_nsu", sa.String(64), nullable=False, unique=True),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("checkout_url", sa.Text(), nullable=True),
        sa.Column("transaction_nsu", sa.String(80), nullable=True),
        sa.Column("invoice_slug", sa.String(80), nullable=True),
        sa.Column("capture_method", sa.String(16), nullable=True),
        sa.Column("paid_amount_cents", sa.Integer(), nullable=True),
        sa.Column("receipt_url", sa.Text(), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_plan_payments_account_id", "plan_payments", ["account_id"])


def downgrade() -> None:
    op.drop_index("ix_plan_payments_account_id", table_name="plan_payments")
    op.drop_table("plan_payments")
    op.drop_column("accounts", "plan_expired_at")
    op.drop_column("accounts", "plan_expired_from")
