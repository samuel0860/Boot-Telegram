"""Bot de vendas POR CLIENTE: token do Telegram e Mercado Pago de cada conta.

Cada conta guarda nas próprias configurações (criptografadas):
    sales_bot_token, sales_bot_id, sales_bot_username, mp_access_token, mp_webhook_secret
A conta principal (dona da plataforma) continua podendo usar o .env (TELEGRAM_BOT_TOKEN, MP_ACCESS_TOKEN,
MP_WEBHOOK_SECRET) — o que estiver no painel tem prioridade.

O aviso de pagamento (webhook) do Mercado Pago de cada conta vai para
    <PUBLIC_BASE_URL>/webhooks/mercadopago/<id da conta>
(a conta principal continua aceitando o endereço antigo /webhooks/mercadopago).
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from config import settings
from core import settings_service, tenancy
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import AppSetting

SECRET_KEYS = {"sales_bot_token", "mp_access_token", "mp_webhook_secret"}
HEARTBEAT = "sales_heartbeat_at"       # sinal de vida do bot de vendas de cada conta


@dataclass(frozen=True)
class SalesConfig:
    account_id: int
    bot_token: str
    bot_username: str
    mp_access_token: str
    mp_webhook_secret: str

    @property
    def bot_ready(self) -> bool:
        return bool(self.bot_token)

    @property
    def payments_ready(self) -> bool:
        return bool(self.mp_access_token)

    @property
    def webhook_ready(self) -> bool:
        return bool(self.mp_webhook_secret)

    @property
    def bot_id(self) -> int | None:
        head = self.bot_token.split(":", 1)[0]
        return int(head) if head.isdigit() else None

    @property
    def webhook_url(self) -> str:
        return webhook_url(self.account_id)


def webhook_url(account_id: int) -> str:
    if account_id == tenancy.PRIMARY_ACCOUNT_ID and settings.webhook_url:
        return settings.webhook_url
    if not settings.public_base_url.startswith("https://"):
        return ""
    return f"{settings.public_base_url}/webhooks/mercadopago/{account_id}"


def from_values(values: dict[str, str], account_id: int) -> SalesConfig:
    primary = account_id == tenancy.PRIMARY_ACCOUNT_ID
    return SalesConfig(
        account_id=account_id,
        bot_token=values.get("sales_bot_token") or (settings.telegram_bot_token if primary else ""),
        bot_username=values.get("sales_bot_username") or (settings.telegram_bot_username if primary else ""),
        mp_access_token=values.get("mp_access_token") or (settings.mp_access_token if primary else ""),
        mp_webhook_secret=values.get("mp_webhook_secret") or (settings.mp_webhook_secret if primary else ""),
    )


def for_account(session: Session | None = None, account_id: int | None = None) -> SalesConfig:
    """Configuração da conta informada (ou da conta da vez)."""
    account_id = account_id or tenancy.account_or_primary()
    if session is None:
        with session_scope() as s:
            return from_values(settings_service.get_all(s, account_id), account_id)
    return from_values(settings_service.get_all(session, account_id), account_id)


def current() -> SalesConfig:
    return for_account()


def owner_of_bot_id(session: Session, bot_id: int) -> int | None:
    """Conta que já usa esse bot do Telegram como bot de vendas (em qualquer conta)."""
    row = session.scalar(select(AppSetting.account_id).where(AppSetting.key == "sales_bot_id",
                                                             AppSetting.value == str(bot_id)),
                         execution_options={ALL_ACCOUNTS: True})
    if row is not None:
        return row
    env_head = (settings.telegram_bot_token or "").split(":", 1)[0]
    return tenancy.PRIMARY_ACCOUNT_ID if env_head == str(bot_id) else None
