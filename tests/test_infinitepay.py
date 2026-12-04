"""Cobrança dos planos pela InfinitePay: checkout, aviso (sem assinatura, conferido na API), vencimento e aviso de plano acabado."""
from __future__ import annotations

import json
import re
from contextlib import contextmanager
from datetime import timedelta

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from admin.auth import hash_password
from config import settings
from core import infinitepay
from core.audit import utcnow
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import Account, AdminUser, PlanPayment, WebhookEvent

PASSWORD = "SenhaForte123"
SECRET = "segredo-infinitepay-123"
CHECKOUT_URL = "https://checkout.infinitepay.com.br/loja/abc123"


class FakeApi:
    """Transporte falso da API da InfinitePay: guarda as chamadas e responde como a documentação."""

    def __init__(self, paid=True, paid_amount=4900):
        self.calls: list[tuple[str, dict, dict]] = []
        self.paid, self.paid_amount = paid, paid_amount

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.calls.append((request.url.path, body, dict(request.headers)))
        if request.url.path == "/links":
            return httpx.Response(200, json={"url": CHECKOUT_URL})
        if request.url.path == "/payment_check":
            return httpx.Response(200, json={"success": True, "paid": self.paid, "amount": 4900,
                                             "paid_amount": self.paid_amount, "installments": 1, "capture_method": "pix"})
        return httpx.Response(404)


@contextmanager
def infinitepay_on(api: FakeApi):
    names = ("infinitepay_handle", "infinitepay_webhook_path")
    old = {n: getattr(settings, n) for n in names}
    object.__setattr__(settings, "infinitepay_handle", "minhaloja")
    object.__setattr__(settings, "infinitepay_webhook_path", SECRET)
    infinitepay.TRANSPORT = httpx.MockTransport(api)
    try:
        yield
    finally:
        infinitepay.TRANSPORT = None
        for n, v in old.items():
            object.__setattr__(settings, n, v)


def client():
    return TestClient(__import__("app").app)


def _csrf(c, url):
    return re.search(r'name="csrf_token" value="([^"]+)"', c.get(url).text).group(1)


def _account(email="pagante@email.com", plan="gratis", paid_until=None):
    with session_scope() as s:
        acc = Account(name="Loja Pagante", email=email, plan=plan, paid_until=paid_until, phone="+5511912345678")
        s.add(acc)
        s.flush()
        s.add(AdminUser(account_id=acc.id, username=email, email=email, password_hash=hash_password(PASSWORD),
                        is_superuser=True))
        return acc.id


def _login(c, email="pagante@email.com"):
    r = c.post("/admin/login", data={"username": email, "password": PASSWORD, "csrf_token": _csrf(c, "/admin/login")})
    assert str(r.url).endswith("/admin/")


def _webhook(c, order, **extra):
    payload = {"invoice_slug": "slug1", "amount": 4900, "paid_amount": 4900, "installments": 1, "capture_method": "pix",
               "transaction_nsu": "tx-1", "order_nsu": order, "receipt_url": "https://comprovante/1", **extra}
    return c.post(f"/webhooks/infinitepay/{SECRET}", content=json.dumps(payload), headers={"Content-Type": "application/json"})


def _checkout(c, plan="pro"):
    r = c.post("/admin/billing/checkout", data={"plan": plan, "csrf_token": _csrf(c, "/admin/billing")},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == CHECKOUT_URL
    with session_scope() as s:
        return s.scalar(select(PlanPayment).order_by(PlanPayment.id.desc())).order_nsu


def test_button_is_disabled_until_configured():
    _account()
    with client() as c:
        _login(c)
        assert "Assinatura em breve" in c.get("/admin/billing").text


def test_checkout_creates_link_with_amount_webhook_and_customer():
    api = FakeApi()
    _account()
    with infinitepay_on(api), client() as c:
        _login(c)
        assert "Assinar o Pro" in c.get("/admin/billing").text
        order = _checkout(c)
    path, body, _ = api.calls[0]
    assert path == "/links" and body["handle"] == "minhaloja" and body["order_nsu"] == order
    assert body["items"][0]["price"] == 4900 and body["items"][0]["quantity"] == 1
    assert body["webhook_url"] == f"{settings.public_base_url}/webhooks/infinitepay/{SECRET}"
    assert body["redirect_url"].endswith("/admin/billing/retorno")
    assert body["customer"]["email"] == "pagante@email.com" and body["customer"]["phone_number"] == "+5511912345678"
    with session_scope() as s:
        p = s.scalar(select(PlanPayment).where(PlanPayment.order_nsu == order))
        assert p.status == "pending" and p.plan == "pro" and p.checkout_url == CHECKOUT_URL


def test_webhook_activates_plan_for_30_days_after_checking_the_api():
    api = FakeApi()
    acc = _account()
    with infinitepay_on(api), client() as c:
        _login(c)
        order = _checkout(c)
        assert _webhook(c, order).text == "plan_pro"
        assert api.calls[-1][0] == "/payment_check"
        assert api.calls[-1][1] == {"handle": "minhaloja", "order_nsu": order, "transaction_nsu": "tx-1", "slug": "slug1"}
        assert _webhook(c, order).text == "already_paid"                    # aviso repetido: nada muda
    with session_scope() as s:
        a = s.get(Account, acc)
        assert a.plan == "pro" and timedelta(days=29) < a.paid_until - utcnow() <= timedelta(days=30)
        p = s.scalar(select(PlanPayment).where(PlanPayment.order_nsu == order))
        assert p.status == "paid" and p.capture_method == "pix" and p.paid_amount_cents == 4900
        events = s.scalars(select(WebhookEvent).where(WebhookEvent.provider == "infinitepay"),
                           execution_options={ALL_ACCOUNTS: True}).all()
        assert events and all(e.signature_valid is False for e in events)


def test_webhook_does_not_trust_the_body():
    api = FakeApi(paid=False)
    acc = _account()
    with infinitepay_on(api), client() as c:
        _login(c)
        order = _checkout(c)
        assert _webhook(c, order).text == "not_paid"                         # a API disse que não foi pago
        api.paid, api.paid_amount = True, 100
        assert _webhook(c, order, transaction_nsu="tx-2").text == "not_paid"   # pagou menos do que custa
        assert _webhook(c, "pedido-que-nao-existe").text == "unknown_order"
        assert c.post("/webhooks/infinitepay/errado", content=b"{}").status_code == 404
    with session_scope() as s:
        assert s.get(Account, acc).plan == "gratis"


def test_return_page_confirms_and_renewal_adds_time():
    api = FakeApi()
    acc = _account(plan="pro", paid_until=utcnow() + timedelta(days=10))
    with infinitepay_on(api), client() as c:
        _login(c)
        order = _checkout(c)
        r = c.get(f"/admin/billing/retorno?order_nsu={order}&slug=slug1&transaction_nsu=tx-1&capture_method=pix")
        assert "Pagamento confirmado" in r.text and "está ativo até" in r.text
        assert str(r.url).endswith("/admin/")                                # volta para a home da pessoa
        assert c.get("/admin/billing/retorno?order_nsu=nao-e-meu&slug=s&transaction_nsu=t").status_code == 200
    with session_scope() as s:
        left = s.get(Account, acc).paid_until - utcnow()
        assert timedelta(days=39) < left <= timedelta(days=40)               # 10 que sobravam + 30


def test_expired_plan_goes_free_and_shows_the_notice():
    acc = _account(plan="pro", paid_until=utcnow() - timedelta(hours=1))
    with client() as c:
        _login(c)
        page = c.get("/admin/billing").text
        assert "Seu plano Pro acabou" in page and "voltou ao plano Grátis" in page
        token = c.post("/api/v1/auth/login", json={"username": "pagante@email.com", "password": PASSWORD}).json()
        assert token["plan"]["key"] == "gratis" and token["plan"]["notice"]["kind"] == "expired"
        assert token["plan"]["notice"]["plan"] == "pro"
        c.post("/admin/billing/aviso-ok", data={"csrf_token": _csrf(c, "/admin/billing")})
        assert "Seu plano Pro acabou" not in c.get("/admin/billing").text
    with session_scope() as s:
        a = s.get(Account, acc)
        assert a.plan == "gratis" and a.paid_until is None and a.plan_expired_from is None


def test_expiring_plan_warns_and_refund_notice_revokes():
    api = FakeApi()
    acc = _account(plan="pro", paid_until=utcnow() + timedelta(days=2))
    with infinitepay_on(api), client() as c:
        _login(c)
        assert "vence em" in c.get("/admin/billing").text
        order = _checkout(c)
        assert _webhook(c, order).text == "plan_pro"
        assert _webhook(c, order, status="refunded", transaction_nsu="tx-9").text == "plan_revoked"
    with session_scope() as s:
        a = s.get(Account, acc)
        assert a.plan == "gratis" and a.paid_until is None
        assert s.scalar(select(PlanPayment).where(PlanPayment.order_nsu == order)).status == "refunded"


def test_api_notice_is_none_for_normal_accounts():
    _account(plan="pro", paid_until=utcnow() + timedelta(days=20))
    with client() as c:
        r = c.post("/api/v1/auth/login", json={"username": "pagante@email.com", "password": PASSWORD}).json()
        assert r["plan"]["key"] == "pro" and r["plan"]["notice"] is None


def test_expired_paid_plan_falls_back_to_free():
    acc = _account(plan="pro")
    with session_scope() as s:
        from core import plans

        a = s.get(Account, acc)
        a.paid_until = utcnow() - timedelta(minutes=1)
        assert plans.for_account(a).key == "gratis"
        a.paid_until = utcnow() + timedelta(days=1)                      # ainda dentro do prazo
        assert plans.for_account(a).key == "pro"
        a.paid_until = None                                             # plano dado à mão: não vence
        assert plans.for_account(a).key == "pro"


def test_webhook_url_answers_a_browser_check_and_csp_allows_the_checkout():
    with infinitepay_on(FakeApi()), client() as c:
        assert c.get(f"/webhooks/infinitepay/{SECRET}").text == "ok"
        assert c.get("/webhooks/infinitepay/errado").status_code == 404
        csp = c.get("/admin/login").headers["content-security-policy"]
        assert "form-action 'self' https://checkout.infinitepay.io" in csp
