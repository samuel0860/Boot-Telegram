"""Esqueci minha senha (e-mail) e cobrança pela Kiwify (sobe/baixa o plano sozinho)."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from contextlib import contextmanager
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from admin.auth import hash_password
from config import settings
from core import mailer, plans
from core.audit import utcnow
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import Account, AdminUser, ApiToken, WebhookEvent
from tests.test_lgpd import CPF

PASSWORD = "SenhaForte123"
SECRET_PATH, TOKEN = "caminho-secreto-123", "tokenkiwify"


@pytest.fixture
def outbox():
    mailer.OUTBOX = []
    yield mailer.OUTBOX
    mailer.OUTBOX = None


@contextmanager
def kiwify_on():
    old = settings.kiwify_webhook_path, settings.kiwify_webhook_token
    object.__setattr__(settings, "kiwify_webhook_path", SECRET_PATH)
    object.__setattr__(settings, "kiwify_webhook_token", TOKEN)
    try:
        yield
    finally:
        object.__setattr__(settings, "kiwify_webhook_path", old[0])
        object.__setattr__(settings, "kiwify_webhook_token", old[1])


def client():
    return TestClient(__import__("app").app)


def _csrf(c, url):
    return re.search(r'name="csrf_token" value="([^"]+)"', c.get(url).text).group(1)


def _customer_account(email="cliente@email.com", plan="gratis"):
    with session_scope() as s:
        acc = Account(name="Loja Cliente", email=email, plan=plan)
        s.add(acc)
        s.flush()
        s.add(AdminUser(account_id=acc.id, username=email, email=email, password_hash=hash_password(PASSWORD),
                        is_superuser=True))
        return acc.id


def _link(msg) -> str:
    text = msg.get_body(("plain",)).get_content()
    return re.search(r"https?://\S+", text.split("Criar nova senha:")[-1]).group(0)


# --------------------------------------------------------------------------- esqueci minha senha
def test_password_reset_by_email(outbox):
    _customer_account()
    with client() as c:
        assert "Esqueci minha senha" in c.get("/admin/login").text
        tok = _csrf(c, "/admin/forgot")
        r = c.post("/admin/forgot", data={"email": "ninguem@email.com", "csrf_token": tok})
        assert "Se existir uma conta" in r.text and outbox == []        # não revela quem tem conta
        c.post("/admin/forgot", data={"email": "Cliente@Email.com", "csrf_token": tok})
        assert len(outbox) == 1 and outbox[0]["To"] == "cliente@email.com"
        link = _link(outbox[0])
        assert link.startswith("https://exemplo.com.br/admin/reset?token=")
        path = link.replace("https://exemplo.com.br", "")

        api = c.post("/api/v1/auth/login", json={"username": "cliente@email.com", "password": PASSWORD}).json()
        page = c.get(path).text
        assert "Criar nova senha" in page
        token = re.search(r'name="token" value="([^"]+)"', page).group(1)
        weak = c.post("/admin/reset", data={"token": token, "password": "curta", "csrf_token": _csrf(c, path)})
        assert "pelo menos 10" in weak.text
        ok = c.post("/admin/reset", data={"token": token, "password": "NovaSenha789", "csrf_token": _csrf(c, path)})
        assert str(ok.url).endswith("/admin/login") and "Senha nova criada" in ok.text
        # o link é de uso único e o app foi desconectado
        assert "Link inválido" in c.get(path).text
        assert c.get("/api/v1/me", headers={"Authorization": f"Bearer {api['token']}"}).status_code == 401
        r = c.post("/admin/login", data={"username": "cliente@email.com", "password": "NovaSenha789",
                                         "csrf_token": _csrf(c, "/admin/login")})
        assert str(r.url).endswith("/admin/")
        assert c.post("/api/v1/auth/forgot", json={"email": "x@y.com"}).status_code == 202


def test_signup_sends_welcome(outbox):
    with client() as c:
        r = c.post("/api/v1/auth/signup", json={"name": "Bia", "email": "bia@email.com", "phone": "11912345678",
                                                "document": CPF, "password": PASSWORD, "accept_terms": True})
        assert r.status_code == 201
    assert outbox and outbox[0]["To"] == "bia@email.com" and "Bem-vindo" in outbox[0]["Subject"]


# --------------------------------------------------------------------------- Kiwify
def _send(c, payload, signed=True, path=SECRET_PATH):
    body = json.dumps(payload).encode()
    sig = hmac.new(TOKEN.encode(), body, hashlib.sha1).hexdigest()
    url = f"/webhooks/kiwify/{path}" + (f"?signature={sig}" if signed else "")
    return c.post(url, content=body, headers={"Content-Type": "application/json"})


def _order(event, email="cliente@email.com", order="ORD1", product="Achadinho Pro - Plano Pro", status="paid",
           next_payment=None, **customer):
    return {"order_id": order, "order_status": status, "webhook_event_type": event, "subscription_id": "SUB1",
            "Product": {"product_id": "prod-x", "product_name": product},
            "Customer": {"full_name": "Cliente Teste", "email": email, **customer},
            "Subscription": {"id": "SUB1", "status": "active",
                             "next_payment": next_payment or (utcnow() + timedelta(days=30)).strftime("%Y-%m-%d")}}


def test_kiwify_security():
    with client() as c:
        assert _send(c, _order("order_approved")).status_code == 503          # não configurado
        with kiwify_on():
            assert _send(c, _order("order_approved"), path="errado").status_code == 404
            body = json.dumps(_order("order_approved")).encode()
            r = c.post(f"/webhooks/kiwify/{SECRET_PATH}?signature=abc", content=body)
            assert r.status_code == 401


def test_kiwify_upgrade_renew_and_refund():
    acc = _customer_account()
    with kiwify_on(), client() as c:
        r = _send(c, _order("order_approved"))
        assert r.status_code == 200 and r.text == "plan_pro"
        assert _send(c, _order("order_approved")).text == "duplicate"           # mesmo aviso de novo
        with session_scope() as s:
            a = s.get(Account, acc)
            assert a.plan == "pro" and a.kiwify_subscription_id == "SUB1" and a.paid_until > utcnow()
            assert plans.for_account(a).key == "pro"

        assert _send(c, _order("subscription_renewed", order="ORD2",
                               product="Achadinho Pro - Agência")).text == "plan_agencia"
        assert _send(c, _order("subscription_canceled", order="ORD3", status="canceled")).text == \
            "plan_until_period_end"
        with session_scope() as s:
            assert s.get(Account, acc).plan == "agencia"              # vale até o fim do período pago
        assert _send(c, _order("order_refunded", order="ORD2", status="refunded")).text == "plan_revoked"
        with session_scope() as s:
            assert s.get(Account, acc).plan == "gratis"
            rows = s.scalars(select(WebhookEvent).where(WebhookEvent.provider == "kiwify"),
                             execution_options={ALL_ACCOUNTS: True}).all()
            assert len(rows) == 4 and all(r.signature_valid for r in rows)


def test_expired_paid_plan_falls_back_to_free():
    acc = _customer_account(plan="pro")
    with session_scope() as s:
        a = s.get(Account, acc)
        a.paid_until = utcnow() - timedelta(days=plans.GRACE_DAYS + 1)
        assert plans.for_account(a).key == "gratis"
        a.paid_until = utcnow() + timedelta(days=1)                      # ainda dentro do prazo
        assert plans.for_account(a).key == "pro"
        a.paid_until = None                                             # plano dado à mão: não vence
        assert plans.for_account(a).key == "pro"


def test_kiwify_creates_account_for_new_buyer(outbox):
    with kiwify_on(), client() as c:
        r = _send(c, _order("order_approved", email="novo@email.com", mobile="+5511912345678", CPF=CPF))
        assert r.text == "account_created"
    with session_scope() as s:
        acc = s.scalar(select(Account).where(Account.email == "novo@email.com"))
        assert acc.plan == "pro" and acc.phone == "+5511912345678" and acc.document_kind == "cpf"
        admin = s.scalar(select(AdminUser).where(AdminUser.email == "novo@email.com"),
                         execution_options={ALL_ACCOUNTS: True})
        assert admin.is_superuser
    text = outbox[0].get_body(("plain",)).get_content()
    password = re.search(r"senha provisória (\S+)\.", text).group(1)
    with client() as c:
        ok = c.post("/api/v1/auth/login", json={"username": "novo@email.com", "password": password})
        assert ok.status_code == 200 and ok.json()["plan"]["key"] == "pro"
    with session_scope() as s:
        assert s.scalar(select(ApiToken).where(ApiToken.admin_user_id == admin.id),
                        execution_options={ALL_ACCOUNTS: True})


def test_unknown_product_is_ignored():
    acc = _customer_account()
    with kiwify_on(), client() as c:
        assert _send(c, _order("order_approved", product="Curso de bolo")).text == "unknown_product"
    with session_scope() as s:
        assert s.get(Account, acc).plan == "gratis"
