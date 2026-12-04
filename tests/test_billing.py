"""Esqueci minha senha (e-mail) e boas-vindas no cadastro."""
from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from admin.auth import hash_password
from core import mailer
from database import session_scope
from models import Account, AdminUser
from tests.test_lgpd import CPF

PASSWORD = "SenhaForte123"


@pytest.fixture
def outbox():
    mailer.OUTBOX = []
    yield mailer.OUTBOX
    mailer.OUTBOX = None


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
