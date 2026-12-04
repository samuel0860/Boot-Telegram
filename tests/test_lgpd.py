"""LGPD do cliente: cadastro mínimo, CPF/CNPJ criptografado, aceite dos termos, exportar e pedir exclusão."""
from __future__ import annotations

import re
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from admin.auth import hash_password
from config import settings
from core import lgpd
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import Account, AdminUser, OfferPost

PASSWORD = "SenhaForte123"
CPF, CNPJ = "529.982.247-25", "11.222.333/0001-81"


@contextmanager
def terms_on(version="2026-12-01"):
    old = settings.terms_version
    object.__setattr__(settings, "terms_version", version)
    try:
        yield
    finally:
        object.__setattr__(settings, "terms_version", old)


@pytest.fixture
def client_account():
    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="dono", password_hash=hash_password(PASSWORD), is_superuser=True))
        acc = Account(name="Loja da Maria", email="maria@cliente.com", plan="pro")
        s.add(acc)
        s.flush()
        s.add(AdminUser(account_id=acc.id, username="maria", email="maria@cliente.com",
                        password_hash=hash_password(PASSWORD), is_superuser=True))
        return acc.id


def _csrf(c, url):
    return re.search(r'name="csrf_token" value="([^"]+)"', c.get(url).text).group(1)


def _login(c, user):
    c.post("/admin/login", data={"username": user, "password": PASSWORD, "csrf_token": _csrf(c, "/admin/login")})


def test_documents_and_phone():
    assert lgpd.parse_document(CPF) == ("cpf", "52998224725")
    assert lgpd.parse_document(CNPJ) == ("cnpj", "11222333000181")
    for bad in ("111.111.111-11", "529.982.247-24", "11.222.333/0001-82", "123"):
        with pytest.raises(lgpd.InvalidData):
            lgpd.parse_document(bad)
    assert lgpd.parse_phone("(11) 91234-5678") == "+5511912345678"
    assert lgpd.parse_phone("+55 21 3333-4444") == "+552133334444"
    with pytest.raises(lgpd.InvalidData):
        lgpd.parse_phone("1234")
    acc = Account(name="x")
    lgpd.set_document(acc, CPF)
    assert "52998224725" not in acc.document_enc and lgpd.document_number(acc) == "52998224725"
    assert lgpd.masked_document(acc) == "***.982.***-25" and len(acc.document_hash) == 64
    assert lgpd.masked_phone("+5511912345678") == "(11) 91234-5678"


def test_client_must_complete_signup_and_accept_terms(client_account):
    with terms_on(), TestClient(__import__("app").app) as c:
        _login(c, "maria")
        r = c.get("/admin/")
        assert str(r.url).endswith("/admin/welcome") and "Complete seu cadastro" in r.text
        assert "/termos" in r.text
        assert str(c.get("/admin/offers/bots").url).endswith("/admin/welcome")

        tok = _csrf(c, "/admin/welcome")
        bad = c.post("/admin/welcome", data={"name": "Maria LTDA", "phone": "123", "document": "111",
                                             "csrf_token": tok})
        assert "Telefone inválido" in bad.text and "CPF ou CNPJ inválido" in bad.text and "aceite os Termos" in bad.text
        ok = c.post("/admin/welcome", data={"name": "Maria LTDA", "phone": "(11) 91234-5678", "document": CNPJ,
                                            "accept": "1", "csrf_token": tok})
        assert str(ok.url).endswith("/admin/") and "Cadastro completo" in ok.text

        with session_scope() as s:
            acc = s.get(Account, client_account)
            admin = s.scalar(select(AdminUser).where(AdminUser.username == "maria"),
                             execution_options={ALL_ACCOUNTS: True})
            assert acc.name == "Maria LTDA" and acc.phone == "+5511912345678" and acc.document_kind == "cnpj"
            assert "11222333000181" not in (acc.document_enc or "")
            assert admin.terms_version == "2026-12-01" and admin.terms_accepted_at and admin.terms_ip

        page = c.get("/admin/account").text
        assert "**.222.***/0001-**" in page and "(11) 91234-5678" in page and "versão 2026-12-01" in page

    # termos novos: pede só o aceite de novo (os dados já estão lá)
    with terms_on("2027-02-01"), TestClient(__import__("app").app) as c:
        _login(c, "maria")
        page = c.get("/admin/").text
        assert "Li e aceito" in page and 'name="document"' not in page and 'name="phone"' not in page


def test_platform_owner_is_not_asked(client_account):
    with terms_on(), TestClient(__import__("app").app) as c:
        _login(c, "dono")
        assert str(c.get("/admin/").url).endswith("/admin/")
        page = c.get("/admin/platform").text
        assert "cadastro incompleto" in page and "Usando ativamente" in page and "nunca entrou" in page


def test_app_signup_flow(client_account):
    with terms_on(), TestClient(__import__("app").app) as c:
        r = c.post("/api/v1/auth/login", json={"username": "maria", "password": PASSWORD})
        assert r.status_code == 200 and r.json()["signup"]["missing"] == ["phone", "document", "terms"]
        h = {"Authorization": "Bearer " + r.json()["token"]}
        blocked = c.get("/api/v1/dashboard", headers=h)
        assert blocked.status_code == 403 and blocked.json()["detail"]["code"] == "signup_required"
        assert c.get("/api/v1/me", headers=h).status_code == 200
        bad = c.post("/api/v1/signup", headers=h, json={"phone": "11912345678", "document": CPF})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "signup_invalid"
        ok = c.post("/api/v1/signup", headers=h, json={"phone": "11912345678", "document": CPF, "accept_terms": True})
        assert ok.status_code == 200 and ok.json()["signup"]["missing"] == []
        assert ok.json()["account"]["document"] == "***.982.***-25"
        assert c.get("/api/v1/dashboard", headers=h).status_code == 200
        export = c.get("/api/v1/account/export", headers=h).json()
        assert export["conta"]["documento"] == "52998224725" and export["acessos"][0]["termos_ip"]


def test_export_and_deletion_request(client_account):
    with TestClient(__import__("app").app) as c:
        _login(c, "maria")
        r = c.get("/admin/account/export")
        assert r.headers["content-disposition"].startswith("attachment") and r.json()["conta"]["nome"] == "Loja da Maria"
        assert "password" not in r.text and "hash" not in r.text
        tok = _csrf(c, "/admin/account")
        assert "Senha incorreta" in c.post("/admin/account/delete-request",
                                           data={"password": "errada-123", "csrf_token": tok}).text
        page = c.post("/admin/account/delete-request", data={"password": PASSWORD, "csrf_token": tok}).text
        assert "Pedido de exclusão registrado" in page
        with session_scope() as s:
            assert s.get(Account, client_account).deletion_requested_at is not None
    with TestClient(__import__("app").app) as c:
        _login(c, "dono")
        assert "pediu exclusão" in c.get("/admin/platform").text and "Pedidos de exclusão" in c.get("/admin/platform").text


def test_public_terms_and_privacy():
    with TestClient(__import__("app").app) as c:
        terms = c.get("/termos").text
        assert "Termos de Uso" in terms and "direito de arrependimento" in terms
        privacy = c.get("/privacidade").text
        assert "criptografado" in privacy and "InfinitePay" in privacy


def test_platform_activity_counts_posts(client_account):
    from core import tenancy
    from core.audit import utcnow
    from models import OfferStatus
    from tests.fakes import make_bot, make_post

    with tenancy.use_account(client_account):
        bot = make_bot("Bot da Maria")
        _, post_id = make_post(bot, status=OfferStatus.POSTED)
    with session_scope() as s:
        s.get(OfferPost, post_id, execution_options={ALL_ACCOUNTS: True}).posted_at = utcnow()
    with TestClient(__import__("app").app) as c:
        _login(c, "dono")
        page = c.get("/admin/platform").text
        assert "1 posts em 7 dias" in page and "Em uso" in page
