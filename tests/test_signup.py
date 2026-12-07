"""Cadastro público (site e app), plano Grátis com 3 posts por dia e a página Meu plano."""
from __future__ import annotations

from decimal import Decimal
import re

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from core import google_auth, plans, tenancy
from core.audit import utcnow
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import Account, AdminUser, OfferBot, OfferStatus
from tests.fakes import make_bot, make_post
from tests.test_api import WEB_ID, _jwks, google_configured, google_token
from tests.test_lgpd import CNPJ, CPF, terms_on

PASSWORD = "SenhaForte123"


def app_client():
    return TestClient(__import__("app").app)


def _csrf(c, url):
    return re.search(r'name="csrf_token" value="([^"]+)"', c.get(url).text).group(1)


def _form(**extra):
    return {"name": "Ana Souza", "email": "ana@email.com", "phone": "(11) 91234-5678", "document": CPF,
            "password": PASSWORD, "accept": "1", **extra}


def _account(email):
    with session_scope() as s:
        acc = s.scalar(select(Account).where(Account.email == email))
        s.expunge(acc)
        return acc


def test_web_signup_creates_free_account_and_logs_in():
    with terms_on(), app_client() as c:
        page = c.get("/admin/login").text
        assert "Criar conta grátis" in page
        tok = _csrf(c, "/admin/signup")
        bad = c.post("/admin/signup", data={**_form(phone="12", document="111", password="curta"), "accept": "",
                                            "csrf_token": tok}).text
        assert "Telefone inválido" in bad and "CPF ou CNPJ inválido" in bad and "aceite os Termos" in bad
        assert "pelo menos 10" in bad
        r = c.post("/admin/signup", data={**_form(), "csrf_token": tok})
        assert str(r.url).endswith("/admin/ajuda") and "Conta criada" in r.text
        assert "Plano Grátis · 0 de 3 posts hoje" in r.text and "Ver planos" in r.text      # aviso do plano
        acc = _account("ana@email.com")
        assert acc.plan == "gratis" and acc.phone == "+5511912345678" and acc.document_kind == "cpf"
        assert "52998224725" not in acc.document_enc
        with session_scope() as s:
            admin = s.scalar(select(AdminUser).where(AdminUser.username == "ana@email.com"),
                             execution_options={ALL_ACCOUNTS: True})
            assert admin.is_superuser and admin.terms_version == "2026-12-01" and admin.terms_ip
        assert "Meu plano" in c.get("/admin/billing").text

    with app_client() as c:   # entra com o e-mail
        page = c.get("/admin/login").text
        assert ">E-mail ou usuário</label>" in page and "seu usuário" not in page
        r = c.post("/admin/login", data={"username": "ANA@email.com", "password": PASSWORD,
                                         "csrf_token": _csrf(c, "/admin/login")})
        assert str(r.url).endswith("/admin/")

    with app_client() as c:   # mesmo e-mail ou mesmo CPF: não cria outra conta grátis
        tok = _csrf(c, "/admin/signup")
        assert "Já existe uma conta com este e-mail" in c.post("/admin/signup", data={**_form(), "csrf_token": tok}).text
        dup = c.post("/admin/signup", data={**_form(email="outra@email.com"), "csrf_token": tok}).text
        assert "Já existe uma conta com este CPF/CNPJ" in dup


def test_google_signup_on_the_website():
    with google_configured(), app_client() as c:
        r = c.get("/admin/login/google", follow_redirects=False)
        loc = httpx.URL(r.headers["location"])
        google_auth.transport = httpx.MockTransport(
            lambda req: httpx.Response(200, json=_jwks()) if req.url.path.endswith("/certs") else httpx.Response(
                200, json={"id_token": google_token(sub="g-nova", email="nova@gmail.com", aud=WEB_ID,
                                                    nonce=loc.params["nonce"])}))
        page = c.get(f"/admin/login/google/callback?code=x&state={loc.params['state']}")
        assert str(page.url).endswith("/admin/signup") and "nova@gmail.com" in page.text
        assert 'name="password"' not in page.text and 'name="email"' not in page.text
        r = c.post("/admin/signup", data={"name": "Nova Loja", "phone": "21987654321", "document": CNPJ, "accept": "1",
                                          "csrf_token": _csrf(c, "/admin/signup")})
        assert str(r.url).endswith("/admin/ajuda")
        with session_scope() as s:
            admin = s.scalar(select(AdminUser).where(AdminUser.google_sub == "g-nova"),
                             execution_options={ALL_ACCOUNTS: True})
            assert admin.email == "nova@gmail.com"


def test_app_signup_and_plans():
    with app_client() as c:
        bad = c.post("/api/v1/auth/signup", json={"phone": "1", "document": "2"})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "signup_invalid"
        r = c.post("/api/v1/auth/signup", json={"name": "Bia", "email": "bia@email.com", "phone": "11912345678",
                                                "document": CPF, "password": PASSWORD, "accept_terms": True,
                                                "device": "Galaxy"})
        assert r.status_code == 201, r.text
        data = r.json()
        assert data["plan"]["key"] == "gratis" and data["plan"]["daily_posts"] == 3 and data["signup"]["missing"] == []
        h = {"Authorization": "Bearer " + data["token"]}
        plans_ = c.get("/api/v1/plans", headers=h).json()
        assert [p["key"] for p in plans_["plans"]] == ["gratis", "pro", "agencia"]
        assert plans_["current"]["posts_left"] == 3 and plans_["plans"][1]["checkout_url"] is None
        assert c.get("/api/v1/dashboard", headers=h).status_code == 200


def test_free_plan_daily_limit():
    from offers import posting

    with session_scope() as s:
        acc = Account(name="Grátis", plan="gratis")
        s.add(acc)
        s.flush()
        acc_id = acc.id
    with tenancy.use_account(acc_id):
        bot_id = make_bot("Bot grátis")
        for i in range(3):
            make_post(bot_id, ext=f"P{i}", status=OfferStatus.POSTED, posted_at=utcnow())
    with session_scope() as s:
        bot = s.get(OfferBot, bot_id, execution_options={ALL_ACCOUNTS: True})
        q = plans.quota(s, plans.spec("gratis"), utcnow(), acc_id)
        assert q == {"used": 3, "limit": 3, "left": 0, "reached": True}
        assert posting._daily_limit_reached(s, bot, utcnow()) is True
        assert bot.state.get("plan_limit_day")
        s.get(Account, acc_id).plan = "pro"
        s.flush()
        assert posting._daily_limit_reached(s, bot, utcnow()) is False
    # a fila não anda no plano Grátis com o limite batido
    with session_scope() as s:
        s.get(Account, acc_id).plan = "gratis"
    with tenancy.use_account(acc_id):
        make_post(bot_id, ext="P9", status=OfferStatus.QUEUED)
        assert posting.claim_next_post(bot_id) is None


def test_plans_and_legacy_key():
    assert plans.spec("start").key == "gratis" and plans.spec(None).key == "gratis"
    assert plans.PLANS["pro"].daily_posts is None and plans.PLANS["gratis"].daily_posts == 3
    assert [p.price for p in plans.PLANS.values()] == [0, Decimal("49.99"), 129]
