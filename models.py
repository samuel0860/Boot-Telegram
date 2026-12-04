"""Models SQLAlchemy de todas as tabelas do PostgreSQL.

Valores monetários usam NUMERIC(12, 2) (Decimal no Python) — nunca FLOAT.
Status são armazenados como VARCHAR + CHECK constraint (fácil de evoluir com
migrations, sem os problemas de ALTER TYPE de enums nativos).
"""
from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from core.tenancy import AccountScoped, inherit_from
from database import Base

MONEY = Numeric(12, 2)


# --------------------------------------------------------------------------- #
# Enums
# --------------------------------------------------------------------------- #
class AccessType(str, enum.Enum):
    ONE_TIME = "one_time"          # pack individual (pagamento único)
    SUBSCRIPTION = "subscription"  # assinatura com validade


class ContentType(str, enum.Enum):
    TELEGRAM_CHAT = "telegram_chat"  # grupo/canal privado (content_value = chat_id)
    LINK = "link"                    # URL externa
    FILE = "file"                    # documento (content_value = file_id do Telegram)
    PHOTO = "photo"                  # foto (file_id)
    VIDEO = "video"                  # vídeo (file_id)
    TEXT = "text"                    # texto livre


class OrderStatus(str, enum.Enum):
    PENDING = "pending"
    PAID = "paid"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    REFUNDED = "refunded"
    FAILED = "failed"


class PaymentStatus(str, enum.Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    REFUNDED = "refunded"
    CHARGED_BACK = "charged_back"


class SubscriptionStatus(str, enum.Enum):
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"


class WebhookStatus(str, enum.Enum):
    RECEIVED = "received"
    PROCESSED = "processed"
    IGNORED = "ignored"
    FAILED = "failed"


def _enum(enum_cls: type[enum.Enum], name: str) -> Enum:
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda e: [m.value for m in e],
        validate_strings=True,
    )


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


# --------------------------------------------------------------------------- #
# Associação plano <-> produtos (um plano libera N produtos/conteúdos)
# --------------------------------------------------------------------------- #
plan_products = Table(
    "plan_products",
    Base.metadata,
    Column("plan_id", Integer, ForeignKey("plans.id", ondelete="CASCADE"), primary_key=True),
    Column("product_id", Integer, ForeignKey("products.id", ondelete="CASCADE"), primary_key=True),
    Index("ix_plan_products_product_id", "product_id"),
)


# --------------------------------------------------------------------------- #
# Tabelas
# --------------------------------------------------------------------------- #
class AccountStatus(str, enum.Enum):
    ACTIVE = "active"          # pagando (ou em teste)
    SUSPENDED = "suspended"    # pagamento atrasado / suspensa pela plataforma: não entra e os bots param
    CANCELED = "canceled"      # assinatura cancelada/reembolsada


class Account(TimestampMixin, Base):
    """Um CLIENTE da plataforma (quem comprou na Kiwify). Tudo o que ele cadastra pertence a esta conta."""

    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str | None] = mapped_column(String(255), index=True)
    plan: Mapped[str] = mapped_column(String(32), nullable=False, server_default="gratis")
    status: Mapped[AccountStatus] = mapped_column(
        _enum(AccountStatus, "account_status"), nullable=False, default=AccountStatus.ACTIVE,
        server_default=AccountStatus.ACTIVE.value)
    is_platform: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    # Kiwify (assinatura que mantém a conta ativa)
    kiwify_subscription_id: Mapped[str | None] = mapped_column(String(80), index=True)
    kiwify_order_id: Mapped[str | None] = mapped_column(String(80))
    paid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Plano pago que venceu (a conta voltou ao Grátis): mostra o aviso até a pessoa renovar ou dispensar.
    plan_expired_from: Mapped[str | None] = mapped_column(String(32))
    plan_expired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)
    # Cadastro (LGPD: só o necessário para o contrato e a nota fiscal). O documento fica criptografado;
    # document_hash (HMAC) serve para achar duplicados sem guardar o número aberto.
    phone: Mapped[str | None] = mapped_column(String(20))
    document_kind: Mapped[str | None] = mapped_column(String(4))        # cpf | cnpj
    document_enc: Mapped[str | None] = mapped_column(Text)
    document_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    deletion_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def is_active(self) -> bool:
        return self.status == AccountStatus.ACTIVE


class PlanPayment(TimestampMixin, Base):
    """Cobrança de plano pelo checkout da InfinitePay (pagamento avulso: vale `plan_period_days` dias)."""

    __tablename__ = "plan_payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True)
    plan: Mapped[str] = mapped_column(String(32), nullable=False)
    order_nsu: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")  # pending|paid|refunded
    checkout_url: Mapped[str | None] = mapped_column(Text)
    transaction_nsu: Mapped[str | None] = mapped_column(String(80))
    invoice_slug: Mapped[str | None] = mapped_column(String(80))
    capture_method: Mapped[str | None] = mapped_column(String(16))
    paid_amount_cents: Mapped[int | None] = mapped_column(Integer)
    receipt_url: Mapped[str | None] = mapped_column(Text)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class User(AccountScoped, TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    username: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str | None] = mapped_column(String(128))
    last_name: Mapped[str | None] = mapped_column(String(128))
    language_code: Mapped[str | None] = mapped_column(String(16))
    source: Mapped[str | None] = mapped_column(String(64))  # parâmetro do /start (ex.: tiktok)
    is_blocked: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    orders: Mapped[list[Order]] = relationship(back_populates="user")
    subscriptions: Mapped[list[Subscription]] = relationship(back_populates="user")

    __table_args__ = (
        UniqueConstraint("account_id", "telegram_id", name="uq_users_account_telegram"),
        Index("ix_users_username", "username"),
        Index("ix_users_created_at", "created_at"),
    )

    @property
    def display_name(self) -> str:
        name = " ".join(p for p in (self.first_name, self.last_name) if p)
        if self.username:
            return f"{name} (@{self.username})" if name else f"@{self.username}"
        return name or str(self.telegram_id)


class Category(AccountScoped, TimestampMixin, Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))

    products: Mapped[list[Product]] = relationship(back_populates="category", order_by="Product.sort_order")

    __table_args__ = (UniqueConstraint("account_id", "slug", name="uq_categories_account_slug"),)


class Product(AccountScoped, TimestampMixin, Base):
    """Produto / pack / conteúdo entregue após o pagamento."""

    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("categories.id", ondelete="SET NULL")
    )
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)  # descrição pública (mostrada antes da compra)
    content_type: Mapped[ContentType] = mapped_column(_enum(ContentType, "content_type"), nullable=False)
    content_value: Mapped[str] = mapped_column(Text, nullable=False)  # conteúdo privado
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))

    category: Mapped[Category | None] = relationship(back_populates="products")
    plans: Mapped[list[Plan]] = relationship(secondary=plan_products, back_populates="products")

    __table_args__ = (
        UniqueConstraint("account_id", "slug", name="uq_products_account_slug"),
        Index("ix_products_category_id_sort_order", "category_id", "sort_order"),
        Index("ix_products_content_type_content_value", "content_type", "content_value"),
    )


class Plan(AccountScoped, TimestampMixin, Base):
    """Plano / oferta exibida no bot."""

    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    price: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default=text("'BRL'"))
    access_type: Mapped[AccessType] = mapped_column(_enum(AccessType, "access_type"), nullable=False)
    # NULL = acesso vitalício (permitido somente para packs one_time)
    duration_days: Mapped[int | None] = mapped_column(Integer)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))

    products: Mapped[list[Product]] = relationship(
        secondary=plan_products, back_populates="plans", order_by="Product.sort_order"
    )

    __table_args__ = (
        UniqueConstraint("account_id", "slug", name="uq_plans_account_slug"),
        CheckConstraint("price > 0", name="price_positive"),
        CheckConstraint("duration_days IS NULL OR duration_days > 0", name="duration_positive"),
        CheckConstraint(
            "access_type <> 'subscription' OR duration_days IS NOT NULL",
            name="subscription_requires_duration",
        ),
        Index("ix_plans_is_active_sort_order", "is_active", "sort_order"),
    )

    @property
    def duration_label(self) -> str:
        if not self.duration_days:
            return "acesso vitalício"
        if self.duration_days == 1:
            return "1 dia"
        if self.duration_days % 30 == 0:
            months = self.duration_days // 30
            return "1 mês" if months == 1 else f"{months} meses"
        return f"{self.duration_days} dias"


class Order(AccountScoped, TimestampMixin, Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    public_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), unique=True, nullable=False, default=uuid.uuid4
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id", ondelete="RESTRICT"), nullable=False)
    # Snapshot do preço no momento da compra (alterar o plano não altera pedidos antigos)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default=text("'BRL'"))
    status: Mapped[OrderStatus] = mapped_column(
        _enum(OrderStatus, "order_status"), nullable=False, default=OrderStatus.PENDING
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Controle de entrega do conteúdo pelo bot (idempotente)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    delivery_error: Mapped[str | None] = mapped_column(Text)
    # Cupom de desconto usado (amount já é o valor com desconto)
    coupon_id: Mapped[int | None] = mapped_column(ForeignKey("coupons.id", ondelete="SET NULL"))
    # Mensagem "seu PIX expirou, quer gerar outro?" já enviada
    recovery_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Oferta de outro plano enviada após a entrega
    upsell_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(back_populates="orders")
    coupon: Mapped[Coupon | None] = relationship()
    plan: Mapped[Plan] = relationship()
    payments: Mapped[list[Payment]] = relationship(back_populates="order", order_by="Payment.id")
    subscription: Mapped[Subscription | None] = relationship(back_populates="order", uselist=False)

    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        Index("ix_orders_user_id_status", "user_id", "status"),
        Index("ix_orders_status_created_at", "status", "created_at"),
        Index(
            "ix_orders_pending_delivery",
            "paid_at",
            postgresql_where=text("status = 'paid' AND delivered_at IS NULL"),
        ),
        Index("ix_orders_coupon_id", "coupon_id"),
        Index(
            "ix_orders_recovery_candidates",
            "expires_at",
            postgresql_where=text("status = 'expired' AND recovery_sent_at IS NULL"),
        ),
    )


class Coupon(AccountScoped, TimestampMixin, Base):
    """Cupom de desconto para os planos vendidos no bot (PIX)."""

    __tablename__ = "coupons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(32), nullable=False)  # sempre MAIÚSCULO (único por conta)
    percent_off: Mapped[int] = mapped_column(Integer, nullable=False)
    # NULL = vale para todos os planos
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id", ondelete="CASCADE"))
    # NULL = ilimitado. Conta somente pedidos PAGOS.
    max_uses: Mapped[int | None] = mapped_column(Integer)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))

    plan: Mapped[Plan | None] = relationship()

    __table_args__ = (
        UniqueConstraint("account_id", "code", name="uq_coupons_account_code"),
        CheckConstraint("percent_off BETWEEN 1 AND 90", name="percent_range"),
        CheckConstraint("max_uses IS NULL OR max_uses > 0", name="max_uses_positive"),
    )


class Payment(AccountScoped, TimestampMixin, Base):
    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_payment_id: Mapped[str] = mapped_column(String(64), nullable=False)
    method: Mapped[str] = mapped_column(String(32), nullable=False, server_default=text("'pix'"))
    status: Mapped[PaymentStatus] = mapped_column(
        _enum(PaymentStatus, "payment_status"), nullable=False, default=PaymentStatus.PENDING
    )
    status_detail: Mapped[str | None] = mapped_column(String(64))
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default=text("'BRL'"))
    pix_qr_code: Mapped[str | None] = mapped_column(Text)          # copia e cola
    pix_qr_code_base64: Mapped[str | None] = mapped_column(Text)   # imagem PNG em base64
    pix_ticket_url: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    validation_error: Mapped[str | None] = mapped_column(Text)
    raw_response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    order: Mapped[Order] = relationship(back_populates="payments")

    __table_args__ = (
        # Impede registrar/processar o mesmo pagamento do provedor duas vezes
        UniqueConstraint("provider", "provider_payment_id", name="uq_payments_provider_payment"),
        Index("ix_payments_order_id", "order_id"),
        Index("ix_payments_status_created_at", "status", "created_at"),
    )


class Subscription(AccountScoped, TimestampMixin, Base):
    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id", ondelete="RESTRICT"), nullable=False)
    # UNIQUE: um pedido gera no máximo um acesso (proteção contra liberação duplicada)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), unique=True, nullable=False
    )
    status: Mapped[SubscriptionStatus] = mapped_column(
        _enum(SubscriptionStatus, "subscription_status"), nullable=False, default=SubscriptionStatus.ACTIVE
    )
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # NULL = vitalício
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoke_reason: Mapped[str | None] = mapped_column(String(255))
    reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Quando o bot removeu o usuário dos grupos/canais após expirar/revogar
    access_removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(back_populates="subscriptions")
    plan: Mapped[Plan] = relationship()
    order: Mapped[Order] = relationship(back_populates="subscription")

    __table_args__ = (
        CheckConstraint("expires_at IS NULL OR expires_at > starts_at", name="valid_period"),
        Index("ix_subscriptions_user_id_status", "user_id", "status"),
        Index("ix_subscriptions_status_expires_at", "status", "expires_at"),
    )

    def is_valid(self, now: datetime) -> bool:
        return (
            self.status == SubscriptionStatus.ACTIVE
            and self.starts_at <= now
            and (self.expires_at is None or self.expires_at > now)
        )


class AccessLog(AccountScoped, Base):
    """Histórico de liberações, acessos e ações administrativas."""

    __tablename__ = "access_logs"

    account_id: Mapped[int | None] = mapped_column(  # type: ignore[assignment]
        Integer, ForeignKey("accounts.id", ondelete="CASCADE"), index=True)   # NULL = evento da plataforma
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    admin_user_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"))
    subscription_id: Mapped[int | None] = mapped_column(ForeignKey("subscriptions.id", ondelete="SET NULL"))
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id", ondelete="SET NULL"))
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    ip_address: Mapped[str | None] = mapped_column(String(45))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    user: Mapped[User | None] = relationship()
    admin_user: Mapped[AdminUser | None] = relationship()

    __table_args__ = (
        Index("ix_access_logs_user_id_created_at", "user_id", "created_at"),
        Index("ix_access_logs_action_created_at", "action", "created_at"),
        Index("ix_access_logs_created_at", "created_at"),
    )


class WebhookEvent(AccountScoped, Base):
    """Eventos recebidos dos provedores (auditoria + idempotência)."""

    __tablename__ = "webhook_events"

    account_id: Mapped[int | None] = mapped_column(  # type: ignore[assignment]
        Integer, ForeignKey("accounts.id", ondelete="CASCADE"), index=True)   # NULL = evento da plataforma
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    event_key: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str | None] = mapped_column(String(64))
    resource_id: Mapped[str | None] = mapped_column(String(64))
    signature_valid: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    status: Mapped[WebhookStatus] = mapped_column(
        _enum(WebhookStatus, "webhook_status"), nullable=False, default=WebhookStatus.RECEIVED
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    result: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("provider", "event_key", name="uq_webhook_events_provider_event_key"),
        Index("ix_webhook_events_resource_id", "resource_id"),
        Index("ix_webhook_events_status_created_at", "status", "created_at"),
    )


class AdminUser(AccountScoped, TimestampMixin, Base):
    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    email: Mapped[str | None] = mapped_column(String(255), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)  # Argon2id
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    is_superuser: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    failed_login_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Verificação em duas etapas (TOTP). O segredo fica criptografado (Fernet).
    totp_secret: Mapped[str | None] = mapped_column(Text)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    totp_last_step: Mapped[int | None] = mapped_column(BigInteger)  # impede reutilizar o mesmo código
    # Entrar com Google: "sub" é o identificador fixo da conta Google (o e-mail pode mudar)
    google_sub: Mapped[str | None] = mapped_column(String(64), unique=True)
    google_email: Mapped[str | None] = mapped_column(String(255))
    # Entrar com Apple (app iOS): "sub" fixo da Apple + o e-mail informado (pode ser o relay privado)
    apple_sub: Mapped[str | None] = mapped_column(String(255), unique=True)
    apple_email: Mapped[str | None] = mapped_column(String(255))
    # Aceite dos Termos de Uso e da Política de Privacidade (versão, quando e de onde)
    terms_version: Mapped[str | None] = mapped_column(String(20))
    terms_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    terms_ip: Mapped[str | None] = mapped_column(String(64))


class ApiToken(AccountScoped, Base):
    """Acesso de um aparelho (app) à API. Guardamos só o hash do token; dá para encerrar pelo painel."""

    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admin_user_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False,
                                               index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    device: Mapped[str] = mapped_column(String(120), nullable=False, server_default="Aplicativo")
    method: Mapped[str] = mapped_column(String(16), nullable=False, server_default="senha")   # senha | google
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_ip: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Push (FCM): token do aparelho que recebe os avisos. Um token só pertence a um aparelho.
    push_token: Mapped[str | None] = mapped_column(String(512), index=True)
    push_platform: Mapped[str | None] = mapped_column(String(8))


class WebLoginToken(AccountScoped, Base):
    """Link de uso único (60 s) para o app abrir o painel já logado. Guardamos só o hash do token."""

    __tablename__ = "web_login_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admin_user_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False,
                                               index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    next_path: Mapped[str] = mapped_column(String(500), nullable=False, server_default="/admin/")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(String(64))


# --------------------------------------------------------------------------- #
# Configurações editáveis pelo painel + bot de promoções (Mercado Livre)
# --------------------------------------------------------------------------- #
class AppSetting(AccountScoped, Base):
    """Configurações chave/valor editadas no painel. Segredos ficam criptografados."""

    __tablename__ = "app_settings"

    account_id: Mapped[int] = mapped_column(  # type: ignore[assignment]
        Integer, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)
    is_secret: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    updated_by_admin_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PlatformSetting(Base):
    """Valores da PLATAFORMA, fora de qualquer conta (ex.: sinal de vida dos processos)."""

    __tablename__ = "platform_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class OfferStatus(str, enum.Enum):
    NEW = "new"              # coletada, aguardando (aprovação manual ou próximo ciclo)
    QUEUED = "queued"        # na fila para o bot publicar no canal
    POSTED = "posted"
    DISCARDED = "discarded"
    FAILED = "failed"


class WaStatus(str, enum.Enum):
    NONE = "none"          # não vai para o WhatsApp
    PENDING = "pending"    # aguardando os limites de envio
    SENT = "sent"
    FAILED = "failed"
    SKIPPED = "skipped"    # expirou na fila (preço poderia estar desatualizado)


class TargetChannel(str, enum.Enum):
    TELEGRAM = "telegram"    # canal ou grupo do Telegram (target_id = @canal ou -100...)
    WHATSAPP = "whatsapp"    # grupo do WhatsApp (target_id = ...@g.us)


class OfferBot(AccountScoped, TimestampMixin, Base):
    """MÓDULO DE OFERTAS: um bot que alimenta os SEUS grupos/canais de ofertas.

    Cada bot tem o próprio token do Telegram (criado no @BotFather), o próprio
    número de WhatsApp (instância da Evolution API) e as próprias configurações
    de busca, modelo do post e ritmo de envio (JSON em `config`).
    """

    __tablename__ = "offer_bots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    telegram_token: Mapped[str | None] = mapped_column(Text)            # criptografado (Fernet)
    telegram_username: Mapped[str | None] = mapped_column(String(64))
    telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    wa_instance: Mapped[str | None] = mapped_column(String(40), unique=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    # Dados de funcionamento (última busca, início do aquecimento do WhatsApp, chats detectados...)
    state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))

    targets: Mapped[list[OfferTarget]] = relationship(
        back_populates="bot", cascade="all, delete-orphan", order_by="OfferTarget.id")


class OfferTarget(AccountScoped, Base):
    """Destino de um bot de ofertas: canal/grupo do Telegram ou grupo do WhatsApp."""

    __tablename__ = "offer_bot_targets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    bot_id: Mapped[int] = mapped_column(ForeignKey("offer_bots.id", ondelete="CASCADE"), nullable=False)
    channel: Mapped[TargetChannel] = mapped_column(_enum(TargetChannel, "target_channel"), nullable=False)
    target_id: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    bot: Mapped[OfferBot] = relationship(back_populates="targets")

    __table_args__ = (
        UniqueConstraint("bot_id", "channel", "target_id", name="uq_offer_bot_targets_bot_channel_target"),
    )


class PromoOffer(AccountScoped, TimestampMixin, Base):
    """Produto coletado no Mercado Livre (compartilhado pelos bots de ofertas).

    O que cada bot fez com a oferta (fila, publicação, WhatsApp) fica em OfferPost.
    """

    __tablename__ = "promo_offers"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    product_url: Mapped[str] = mapped_column(Text, nullable=False)
    affiliate_url: Mapped[str | None] = mapped_column(Text)
    headline: Mapped[str | None] = mapped_column(String(120))   # {chamada} do modelo do post
    coupon: Mapped[str | None] = mapped_column(String(40))      # {cupom} do modelo do post
    image_url: Mapped[str | None] = mapped_column(Text)
    price: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    original_price: Mapped[Decimal | None] = mapped_column(MONEY)
    discount_pct: Mapped[int | None] = mapped_column(Integer)
    free_shipping: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    category_id: Mapped[str | None] = mapped_column(String(32))
    source: Mapped[str | None] = mapped_column(String(100))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Detector de desconto falso: motivo quando o "De" parece inflado (None = desconto parece real)
    price_note: Mapped[str | None] = mapped_column(String(200))
    # Dados da loja usados na pontuação e na prova social do post (quando a loja informa)
    commission_rate: Mapped[Decimal | None] = mapped_column(Numeric(6, 4))   # 0.0800 = 8%
    rating: Mapped[Decimal | None] = mapped_column(Numeric(3, 2))            # 4.80
    sold: Mapped[int | None] = mapped_column(Integer)                         # unidades vendidas

    posts: Mapped[list[OfferPost]] = relationship(back_populates="offer", cascade="all, delete-orphan")

    __table_args__ = (
        UniqueConstraint("account_id", "platform", "external_id", name="uq_promo_offers_account_platform_external"),
        CheckConstraint("price > 0", name="price_positive"),
    )

    @property
    def link(self) -> str:
        return self.affiliate_url or self.product_url


class PriceHistory(AccountScoped, Base):
    """Preço visto de cada oferta (no máximo um registro por dia, ou quando o preço muda)."""

    __tablename__ = "promo_price_history"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    offer_id: Mapped[int] = mapped_column(ForeignKey("promo_offers.id", ondelete="CASCADE"), nullable=False)
    price: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    original_price: Mapped[Decimal | None] = mapped_column(MONEY)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_promo_price_history_offer_id_seen_at", "offer_id", "seen_at"),)


class OfferPost(AccountScoped, TimestampMixin, Base):
    """O que UM bot de ofertas fez com UMA oferta: aprovação, fila, envio ao Telegram e ao WhatsApp."""

    __tablename__ = "offer_posts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    offer_id: Mapped[int] = mapped_column(ForeignKey("promo_offers.id", ondelete="CASCADE"), nullable=False)
    bot_id: Mapped[int] = mapped_column(ForeignKey("offer_bots.id", ondelete="CASCADE"), nullable=False)
    status: Mapped[OfferStatus] = mapped_column(
        _enum(OfferStatus, "offer_status"), nullable=False, default=OfferStatus.NEW
    )
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    tg_messages: Mapped[list[Any] | None] = mapped_column(JSONB)   # [{"target": "...", "message_id": 123}]
    error: Mapped[str | None] = mapped_column(Text)
    wa_status: Mapped[WaStatus] = mapped_column(
        _enum(WaStatus, "wa_status"), nullable=False, default=WaStatus.NONE, server_default=WaStatus.NONE.value
    )
    wa_queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    wa_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    wa_error: Mapped[str | None] = mapped_column(Text)

    offer: Mapped[PromoOffer] = relationship(back_populates="posts")
    bot: Mapped[OfferBot] = relationship()

    __table_args__ = (
        UniqueConstraint("offer_id", "bot_id", name="uq_offer_posts_offer_bot"),
        Index("ix_offer_posts_bot_id_status_queued_at", "bot_id", "status", "queued_at"),
        Index("ix_offer_posts_bot_id_posted_at", "bot_id", "posted_at"),
        Index("ix_offer_posts_bot_id_wa_status_wa_queued_at", "bot_id", "wa_status", "wa_queued_at"),
        Index("ix_offer_posts_bot_id_wa_sent_at", "bot_id", "wa_sent_at"),
    )


# Registros novos sem conta da vez herdam a conta do "pai"
inherit_from("Order", ("user_id", "User"), ("plan_id", "Plan"))
inherit_from("Payment", ("order_id", "Order"))
inherit_from("Subscription", ("order_id", "Order"), ("user_id", "User"))
inherit_from("Product", ("category_id", "Category"))
inherit_from("AccessLog", ("user_id", "User"), ("order_id", "Order"), ("admin_user_id", "AdminUser"))
inherit_from("OfferTarget", ("bot_id", "OfferBot"))
inherit_from("OfferPost", ("bot_id", "OfferBot"), ("offer_id", "PromoOffer"))
inherit_from("PriceHistory", ("offer_id", "PromoOffer"))
inherit_from("ApiToken", ("admin_user_id", "AdminUser"))
