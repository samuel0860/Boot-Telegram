"""InfinitePay: checkout avulso dos planos (Pix e cartão). Cada pagamento vale `plan_period_days` dias.

Como funciona (confirmado na documentação oficial do Checkout Integrado, 04/12/2026):
- Criar o link: POST https://api.checkout.infinitepay.io/links com a InfiniteTag (handle), os itens (preço em
  centavos), `order_nsu` (nosso número do pedido), `redirect_url` e `webhook_url`. A resposta traz a `url` do checkout.
- O aviso de pagamento (webhook) NÃO tem assinatura. Por isso (1) o endereço leva um segredo
  (INFINITEPAY_WEBHOOK_PATH) e (2) nada é liberado só pelo que o aviso diz: sempre se confere em
  POST /payment_check (handle, order_nsu, transaction_nsu, slug) e só vale com `paid: true`.
- Não existe cobrança recorrente: passou o prazo, a conta volta ao Grátis (plans.expire_if_overdue) e a pessoa paga de novo.
- Não existe API de estorno: reembolso é feito pelo app/conta web da InfinitePay. Depois, a equipe tira o plano
  em /admin/platform (ou o aviso `refunded`/`canceled`, se a InfinitePay mandar um campo de status, faz isso sozinho).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from config import settings
from core import plans
from core.audit import log_event, utcnow
from core.tenancy import ALL_ACCOUNTS, unscoped
from database import session_scope
from models import Account, AccountStatus, PlanPayment, WebhookEvent, WebhookStatus

logger = logging.getLogger("infinitepay")
PROVIDER = "infinitepay"
API = "https://api.checkout.infinitepay.io"
TRANSPORT: httpx.BaseTransport | None = None   # testes trocam por um transporte falso
OPTS = {ALL_ACCOUNTS: True}
REVOKE_WORDS = ("refund", "estorn", "cancel", "chargeback")


class CheckoutError(Exception):
    """Mensagem pronta para mostrar ao cliente."""


def enabled() -> bool:
    return bool(settings.infinitepay_handle and settings.infinitepay_webhook_path and settings.public_base_url)


def webhook_url() -> str:
    if not enabled():
        return ""
    return f"{settings.public_base_url}/webhooks/infinitepay/{settings.infinitepay_webhook_path}"


def ping_ok(path_secret: str) -> bool:
    return bool(settings.infinitepay_webhook_path) and hmac.compare_digest(path_secret, settings.infinitepay_webhook_path)


def _client() -> httpx.Client:
    headers = {"Content-Type": "application/json"}
    if settings.infinitepay_api_key:
        headers["X-Api-Key"] = settings.infinitepay_api_key
    return httpx.Client(base_url=API, headers=headers, timeout=15, transport=TRANSPORT)


def create_checkout(session, account: Account, plan: plans.PlanSpec) -> PlanPayment:
    """Cria o pedido e o link de pagamento. A URL é guardada na hora (a API não deixa consultar depois)."""
    if not enabled():
        raise CheckoutError("O pagamento online ainda não está configurado.")
    if plan.is_free:
        raise CheckoutError("Esse plano não precisa de pagamento.")
    order_nsu = uuid.uuid4().hex
    amount = int(plan.price * 100)
    days = settings.plan_period_days
    body: dict = {
        "handle": settings.infinitepay_handle,
        "order_nsu": order_nsu,
        "items": [{"quantity": 1, "price": amount, "description": f"{settings.app_name} {plan.name} · {days} dias"}],
        "redirect_url": f"{settings.public_base_url}/admin/billing/retorno",
        "webhook_url": webhook_url(),
    }
    customer = {k: v for k, v in {"name": account.name, "email": account.email, "phone_number": account.phone}.items() if v}
    if customer:
        body["customer"] = customer
    try:
        with _client() as http:
            resp = http.post("/links", json=body)
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("InfinitePay: falha ao criar o link: %s", exc)
        raise CheckoutError("Não foi possível abrir o pagamento agora. Tente de novo em instantes.") from exc
    url = str((data or {}).get("url") or (data or {}).get("checkout_url") or (data or {}).get("link") or "")
    if not url.startswith("https://"):
        logger.warning("InfinitePay: resposta sem URL de checkout: %s", str(data)[:300])
        raise CheckoutError("Não foi possível abrir o pagamento agora. Tente de novo em instantes.")
    payment = PlanPayment(account_id=account.id, plan=plan.key, order_nsu=order_nsu, amount_cents=amount,
                          status="pending", checkout_url=url)
    session.add(payment)
    log_event(session, "infinitepay_checkout_created", account_id=account.id, plan=plan.key, order=order_nsu)
    session.flush()
    return payment


def _payment_check(order_nsu: str, transaction_nsu: str, slug: str) -> dict:
    body = {"handle": settings.infinitepay_handle, "order_nsu": order_nsu, "transaction_nsu": transaction_nsu, "slug": slug}
    with _client() as http:
        resp = http.post("/payment_check", json=body)
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, dict) else {}


def confirm(session, order_nsu: str, transaction_nsu: str, slug: str, *, capture_method: str = "",
            receipt_url: str = "") -> tuple[str, PlanPayment | None]:
    """Confere o pagamento na InfinitePay e libera o plano. Seguro de repetir (webhook + volta do cliente)."""
    payment = session.scalar(select(PlanPayment).where(PlanPayment.order_nsu == order_nsu).with_for_update())
    if payment is None:
        return "unknown_order", None
    if payment.status == "paid":
        return "already_paid", payment
    if payment.status == "refunded":
        return "refunded_order", payment
    if not (transaction_nsu and slug):
        return "waiting", payment
    try:
        check = _payment_check(order_nsu, transaction_nsu, slug)
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError(f"payment_check falhou: {exc}") from exc   # quem chamou deixa a InfinitePay tentar de novo
    paid_amount = int(check.get("paid_amount") or 0)
    if not (check.get("success") and check.get("paid")) or paid_amount < payment.amount_cents:
        return "not_paid", payment
    now = utcnow()
    account = session.get(Account, payment.account_id)
    if account is None:
        return "account_missing", payment
    # renovar o MESMO plano soma ao que sobrou; trocar de plano começa agora
    base = account.paid_until if (account.plan == payment.plan and account.paid_until and account.paid_until > now) else now
    period_end = base + timedelta(days=settings.plan_period_days)
    payment.status, payment.paid_at, payment.period_end = "paid", now, period_end
    payment.transaction_nsu, payment.invoice_slug = transaction_nsu[:80], slug[:80]
    payment.paid_amount_cents = paid_amount
    method = str(check.get("capture_method") or capture_method or "")[:16]
    payment.capture_method = method or None
    payment.receipt_url = receipt_url[:500] or None
    account.plan, account.paid_until = payment.plan, period_end
    account.status = AccountStatus.ACTIVE
    account.plan_expired_from = account.plan_expired_at = None
    log_event(session, "infinitepay_plan_activated", account_id=account.id, plan=payment.plan, order=order_nsu,
              until=period_end.isoformat())
    session.flush()
    return f"plan_{payment.plan}", payment


def _revoke(session, payment: PlanPayment) -> str:
    payment.status = "refunded"
    account = session.get(Account, payment.account_id)
    if account is not None and account.plan == payment.plan and payment.period_end \
            and account.paid_until and account.paid_until <= payment.period_end:
        account.plan, account.paid_until = plans.DEFAULT_PLAN, None
    log_event(session, "infinitepay_plan_revoked", account_id=payment.account_id, order=payment.order_nsu)
    return "plan_revoked"


def handle(path_secret: str, body: bytes) -> tuple[int, str]:
    """Aviso da InfinitePay. Responde 200 quando recebeu; erro (500) só se vale tentar de novo."""
    if not settings.infinitepay_webhook_path:
        return 503, "infinitepay webhook not configured"
    if not hmac.compare_digest(path_secret, settings.infinitepay_webhook_path):
        return 404, "not found"
    try:
        payload = json.loads(body or b"{}")
        if not isinstance(payload, dict):
            raise ValueError
    except ValueError:
        return 400, "invalid json"
    order_nsu = str(payload.get("order_nsu") or "")[:64]
    transaction_nsu = str(payload.get("transaction_nsu") or "")[:80]
    slug = str(payload.get("invoice_slug") or payload.get("slug") or "")[:80]
    hint = " ".join(str(payload.get(k) or "") for k in ("event", "event_type", "type", "status")).lower()
    key = hashlib.sha256(body or b"").hexdigest()[:40]
    with unscoped(), session_scope() as s:
        inserted = s.scalar(
            pg_insert(WebhookEvent).values(
                account_id=None, provider=PROVIDER, event_key=key, event_type=(hint.strip() or None) and hint.strip()[:64],
                resource_id=order_nsu or None, signature_valid=False, status=WebhookStatus.RECEIVED, payload=payload)
            .on_conflict_do_nothing(index_elements=["provider", "event_key"]).returning(WebhookEvent.id))
        row = s.get(WebhookEvent, inserted) if inserted is not None else None
        try:
            if any(w in hint for w in REVOKE_WORDS):
                payment = s.scalar(select(PlanPayment).where(PlanPayment.order_nsu == order_nsu))
                result = _revoke(s, payment) if payment is not None and payment.status == "paid" else "ignored_event"
                account_id = payment.account_id if payment is not None else None
            else:
                result, payment = confirm(s, order_nsu, transaction_nsu, slug,
                                          capture_method=str(payload.get("capture_method") or ""),
                                          receipt_url=str(payload.get("receipt_url") or ""))
                account_id = payment.account_id if payment is not None else None
        except Exception as exc:   # noqa: BLE001 - registra e deixa a InfinitePay tentar de novo
            s.rollback()
            logger.exception("Erro ao processar aviso da InfinitePay (pedido %s)", order_nsu)
            if inserted is not None:
                with session_scope() as s2:
                    ev = s2.get(WebhookEvent, inserted, execution_options=OPTS)
                    if ev is not None:
                        ev.status, ev.error = WebhookStatus.FAILED, str(exc)[:500]
            return 500, "error"
        if row is not None:
            row.status = WebhookStatus.PROCESSED if result.startswith(("plan_", "already_")) else WebhookStatus.IGNORED
            row.result, row.account_id, row.processed_at = result[:64], account_id, utcnow()
    return 200, result
