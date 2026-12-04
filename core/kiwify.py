"""Kiwify: o aviso de venda (webhook) sobe ou baixa o plano da conta sozinho.

Segurança: o endereço tem um segredo (KIWIFY_WEBHOOK_PATH) e, quando a Kiwify manda `?signature=`
(HMAC-SHA1 do corpo com o token do webhook, KIWIFY_WEBHOOK_TOKEN), a assinatura também é conferida.

Eventos:
- compra aprovada / assinatura renovada → plano do produto, válido até a próxima cobrança.
  Sem conta com esse e-mail? Cria a conta e manda o acesso por e-mail (quem comprou direto na Kiwify).
- reembolso / chargeback → volta ao Grátis na hora.
- assinatura cancelada / atrasada → mantém até o fim do período pago; depois vira Grátis sozinho
  (plans.for_account, com carência de alguns dias).
Todo aviso fica em webhook_events (auditoria) e o mesmo aviso repetido é ignorado.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from config import settings
from core import lgpd, plans
from core.audit import log_event, utcnow
from core.tenancy import ALL_ACCOUNTS, unscoped
from database import session_scope
from models import Account, AccountStatus, AdminUser, WebhookEvent, WebhookStatus

logger = logging.getLogger("kiwify")
PROVIDER = "kiwify"
OPTS = {ALL_ACCOUNTS: True}
APPROVED = {"order_approved", "subscription_renewed", "paid", "approved"}
REVOKE_NOW = {"order_refunded", "chargeback", "refunded", "chargedback"}
END_OF_PERIOD = {"subscription_canceled", "subscription_late", "canceled", "late"}


@dataclass
class Result:
    status: int
    message: str


def valid_signature(body: bytes, signature: str | None) -> bool | None:
    """None = sem token/assinatura para conferir; True/False = conferida."""
    if not settings.kiwify_webhook_token or not signature:
        return None
    expected = hmac.new(settings.kiwify_webhook_token.encode(), body, hashlib.sha1).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


def _parse_date(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _event(payload: dict) -> str:
    ev = str(payload.get("webhook_event_type") or "").strip().lower()
    return ev or str(payload.get("order_status") or "").strip().lower()


def handle(path_secret: str, body: bytes, query: dict) -> Result:
    if not settings.kiwify_webhook_path:
        return Result(503, "kiwify webhook not configured")
    if not hmac.compare_digest(path_secret, settings.kiwify_webhook_path):
        return Result(404, "not found")
    sig = valid_signature(body, query.get("signature"))
    if sig is False:
        logger.warning("Aviso da Kiwify com assinatura inválida")
        return Result(401, "invalid signature")
    try:
        payload = json.loads(body or b"{}")
        if not isinstance(payload, dict):
            raise ValueError
    except ValueError:
        return Result(400, "invalid json")

    event = _event(payload)
    order_id = str(payload.get("order_id") or payload.get("id") or "")[:64]
    status = str(payload.get("order_status") or "")[:32]
    key = f"{order_id}:{event}:{status}"[:128]
    with unscoped(), session_scope() as s:
        inserted = s.scalar(
            pg_insert(WebhookEvent).values(
                account_id=None, provider=PROVIDER, event_key=key, event_type=event[:64] or None,
                resource_id=order_id or None, signature_valid=bool(sig), status=WebhookStatus.RECEIVED,
                payload=payload).on_conflict_do_nothing(index_elements=["provider", "event_key"])
            .returning(WebhookEvent.id))
        if inserted is None:
            return Result(200, "duplicate")
        row = s.get(WebhookEvent, inserted)
        try:
            result, account_id = _apply(s, payload, event)
        except Exception as exc:   # noqa: BLE001 - registra e deixa a Kiwify tentar de novo
            s.rollback()
            logger.exception("Erro ao processar aviso da Kiwify %s", key)
            with session_scope() as s2:
                ev = s2.get(WebhookEvent, inserted, execution_options=OPTS)
                if ev is not None:
                    ev.status, ev.error = WebhookStatus.FAILED, str(exc)[:500]
            return Result(500, "error")
        row.status = WebhookStatus.PROCESSED if result.startswith(("plan_", "account_")) else WebhookStatus.IGNORED
        row.result, row.account_id, row.processed_at = result[:64], account_id, utcnow()
    return Result(200, result)


def _find_account(s, sub_id: str, email: str) -> Account | None:
    if sub_id:
        acc = s.scalar(select(Account).where(Account.kiwify_subscription_id == sub_id))
        if acc is not None:
            return acc
    if not email:
        return None
    acc = s.scalar(select(Account).where(func.lower(Account.email) == email, Account.is_platform.is_(False)))
    if acc is not None:
        return acc
    admin = s.scalar(select(AdminUser).where(or_(func.lower(AdminUser.email) == email,
                                                 func.lower(AdminUser.username) == email)), execution_options=OPTS)
    return s.get(Account, admin.account_id) if admin else None


def _apply(s, payload: dict, event: str) -> tuple[str, int | None]:
    customer = payload.get("Customer") or payload.get("customer") or {}
    product = payload.get("Product") or payload.get("product") or {}
    subscription = payload.get("Subscription") or payload.get("subscription") or {}
    email = str(customer.get("email") or "").strip().lower()
    sub_id = str(payload.get("subscription_id") or subscription.get("id") or "")[:80]
    account = _find_account(s, sub_id, email)

    if event in APPROVED:
        plan = plans.product_plan(str(product.get("product_id") or product.get("id") or ""),
                                  str(product.get("product_name") or product.get("name") or ""))
        if plan is None or plan.is_free:
            return "unknown_product", account.id if account else None
        created_password = None
        if account is None:
            if not email:
                return "no_email", None
            account, created_password = _create(s, customer, email)
        if account.is_platform:
            return "platform_ignored", account.id
        next_payment = _parse_date(subscription.get("next_payment") or payload.get("next_payment"))
        frequency = str((subscription.get("plan") or {}).get("frequency") or "").lower()
        default = timedelta(days=366 if "year" in frequency or "anual" in frequency else 32)
        account.plan = plan.key
        account.status = AccountStatus.ACTIVE
        account.paid_until = next_payment if next_payment and next_payment > utcnow() else utcnow() + default
        account.plan_expired_from = account.plan_expired_at = None
        account.kiwify_subscription_id = sub_id or account.kiwify_subscription_id
        account.kiwify_order_id = str(payload.get("order_id") or "")[:80] or account.kiwify_order_id
        log_event(s, "kiwify_plan_activated", account_id=account.id, plan=plan.key, event=event)
        s.flush()
        if created_password:
            from core.signup import welcome
            welcome(email, account.name, created_password)
            return "account_created", account.id
        return f"plan_{plan.key}", account.id

    if account is None:
        return "account_not_found", None
    if event in REVOKE_NOW:
        account.plan, account.paid_until = plans.DEFAULT_PLAN, None
        log_event(s, "kiwify_plan_revoked", account_id=account.id, event=event)
        return "plan_revoked", account.id
    if event in END_OF_PERIOD:
        log_event(s, "kiwify_subscription_ending", account_id=account.id, event=event,
                  paid_until=account.paid_until.isoformat() if account.paid_until else None)
        return "plan_until_period_end", account.id
    return "ignored_event", account.id


def _create(s, customer: dict, email: str) -> tuple[Account, str]:
    """Quem comprou direto na Kiwify sem ter conta: cria com os dados da compra."""
    from admin.views.platform import create_account

    name = str(customer.get("full_name") or customer.get("name") or email.split("@")[0])[:120]
    account, password = create_account(s, name, email, plans.DEFAULT_PLAN)
    phone = str(customer.get("mobile") or customer.get("phone") or "")
    document = str(customer.get("CPF") or customer.get("cpf") or customer.get("cnpj") or customer.get("CNPJ") or "")
    try:
        account.phone = lgpd.parse_phone(phone) if phone else None
    except lgpd.InvalidData:
        pass
    if document:
        try:
            _, number = lgpd.parse_document(document)
            if not s.scalar(select(Account.id).where(Account.document_hash == lgpd.document_hash(number))):
                lgpd.set_document(account, document)
        except lgpd.InvalidData:
            pass
    log_event(s, "kiwify_account_created", account_id=account.id)
    return account, password


def webhook_url() -> str:
    if not settings.kiwify_webhook_path or not settings.public_base_url:
        return ""
    return f"{settings.public_base_url}/webhooks/kiwify/{settings.kiwify_webhook_path}"

