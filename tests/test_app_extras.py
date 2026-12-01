"""App: configuração remota, link do painel já logado, pedido de exclusão e Entrar com Apple."""
from __future__ import annotations

import base64
import json
import re
import time
from contextlib import contextmanager
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from admin import totp
from admin.auth import hash_password
from config import settings
from core import apple_auth, tenancy, web_login
from core.audit import utcnow
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import AccessLog, Account, AccountStatus, AdminUser, WebLoginToken
from tests.fakes import make_bot

PASSWORD = "SenhaForte123"
BUNDLE = "br.com.raizdev.achadinhopro"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CPF = "529.982.247-25"
OPTS = {ALL_ACCOUNTS: True}


def client():
    from app import app
    return TestClient(app)


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def login(c, username, password=PASSWORD, **extra):
    return c.post("/api/v1/auth/login", json={"username": username, "password": password, "device": "iPhone",
                                              **extra})


def _csrf(c, url):
    return re.search(r'name="csrf_token" value="([^"]+)"', c.get(url).text).group(1)


@pytest.fixture
def two_accounts():
    """Conta 1 (plataforma, "dono") com um bot e a conta da Maria (cliente) com outro bot."""
    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="dono", email="dono@loja.com", password_hash=hash_password(PASSWORD),
                        is_superuser=True))
        acc = Account(name="Loja da Maria", email="maria@cliente.com", plan="pro")
        s.add(acc)
        s.flush()
        s.add(AdminUser(account_id=acc.id, username="maria@cliente.com", email="maria@cliente.com",
                        password_hash=hash_password(PASSWORD), is_superuser=True))
        s.add(AdminUser(account_id=acc.id, username="ajudante", email="ajudante@cliente.com",
                        password_hash=hash_password(PASSWORD), is_superuser=False))
        maria = acc.id
    make_bot("Bot do Dono", telegram=("@dono",))
    with tenancy.use_account(maria):
        make_bot("Bot da Maria", telegram=("@maria",))
    return maria


# --------------------------------------------------------------------------- #
# GET /app/config
# --------------------------------------------------------------------------- #
def test_app_config_public_defaults_and_cache():
    with client() as c:
        r = c.get("/api/v1/app/config")
        assert r.status_code == 200
        assert r.headers["cache-control"] == "public, max-age=300"
        data = r.json()
        assert data["min_version"] == "1.0.0" and data["latest_version"] == "1.0.0"
        assert data["store_urls"] == {"android": f"https://play.google.com/store/apps/details?id={BUNDLE}",
                                      "ios": None}
        assert data["maintenance_message"] is None
        assert data["features"] == {"dashboard": True, "bots": True, "offers": True, "offer_import": True,
                                    "finance": True, "plan": True, "account": True, "google_login": False,
                                    "apple_login": False}
        paths = {i["path"] for i in data["web_menu"]}
        assert {"/admin/offers/settings", "/admin/offers/bots", "/admin/sales-bot", "/admin/offers/stats",
                "/admin/ajuda"} <= paths
        assert all(web_login.valid_next(p) for p in paths)
        assert all(set(i) == {"title", "icon", "path"} for i in data["web_menu"])
        assert data["web_base_url"] == "https://exemplo.com.br"
        assert data["terms_url"] == "https://exemplo.com.br/termos"
        assert data["privacy_url"] == "https://exemplo.com.br/privacidade"
        # o resto da API continua sem cache
        assert c.get("/api/v1/me").headers["cache-control"] == "no-store"
        # todos os caminhos do menu existem no painel
        for p in paths:
            assert c.get(p, follow_redirects=False).status_code in (200, 303), p


def test_app_config_edited_by_platform_without_deploy(two_accounts):
    with client() as c:
        tok = _csrf(c, "/admin/login")
        c.post("/admin/login", data={"username": "dono", "password": PASSWORD, "csrf_token": tok})
        tok = _csrf(c, "/admin/platform")
        assert "Configuração do app" in c.get("/admin/platform").text or "Aplicativo" in c.get("/admin/platform").text
        bad = c.post("/admin/platform/app", data={"csrf_token": tok, "min_version": "2.0.0",
                                                  "latest_version": "1.0.0"})
        assert "não pode ser maior" in bad.text
        c.post("/admin/platform/app", data={
            "csrf_token": tok, "min_version": "1.2.0", "latest_version": "1.3.1",
            "store_ios": "https://apps.apple.com/app/id123", "maintenance_message": "Manutenção até as 14h.",
            "features": ["dashboard", "bots", "offers", "finance", "plan", "account"]})
        data = c.get("/api/v1/app/config").json()
        assert data["min_version"] == "1.2.0" and data["latest_version"] == "1.3.1"
        assert data["store_urls"]["ios"] == "https://apps.apple.com/app/id123"
        assert data["maintenance_message"] == "Manutenção até as 14h."
        assert data["features"]["offer_import"] is False and data["features"]["bots"] is True
    # cliente comum não mexe na configuração do app
    with client() as c:
        tok = _csrf(c, "/admin/login")
        c.post("/admin/login", data={"username": "maria@cliente.com", "password": PASSWORD, "csrf_token": tok})
        tok = _csrf(c, "/admin/account")
        r = c.post("/admin/platform/app", data={"csrf_token": tok, "min_version": "9.0.0", "latest_version": "9.0.0"})
        assert r.status_code == 403
        assert c.get("/api/v1/app/config").json()["min_version"] == "1.2.0"


# --------------------------------------------------------------------------- #
# POST /web-session  +  GET /admin/app-login
# --------------------------------------------------------------------------- #
def _link(c, token, next_path="/admin/offers/bots"):
    r = c.post("/api/v1/web-session", headers=auth(token), json={"next": next_path})
    assert r.status_code == 200, r.text
    return r.json()


def _path(url: str) -> str:
    parts = urlsplit(url)
    return parts.path + "?" + parts.query


def test_web_session_link_opens_panel_once(two_accounts):
    with client() as c:
        token = login(c, "maria@cliente.com").json()["token"]
        assert c.post("/api/v1/web-session", json={"next": "/admin/"}).status_code == 401
        data = _link(c, token, "/admin/offers/bots?x=1")
        assert data["url"].startswith("https://exemplo.com.br/admin/app-login?t=wl_")
        t = parse_qs(urlsplit(data["url"]).query)["t"][0]
        with session_scope() as s:
            row = s.scalar(select(WebLoginToken), execution_options=OPTS)
            assert t not in row.token_hash and len(row.token_hash) == 64
            assert row.expires_at - utcnow() <= timedelta(seconds=61)
        assert data["expires_at"].startswith(str(utcnow().year))

    with client() as browser:
        r = browser.get(_path(data["url"]), follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/admin/offers/bots?x=1"
        page = browser.get("/admin/offers/bots").text
        assert "Bot da Maria" in page and "Bot do Dono" not in page
        # a sessão é igual à do login normal: tem CSRF e dá para sair
        browser.post("/admin/logout", data={"csrf_token": _csrf(browser, "/admin/account")})
        assert browser.get("/admin/", follow_redirects=False).headers["location"] == "/admin/login"
        # segundo uso: volta para o login com aviso, sem script na página
        r = browser.get(_path(data["url"]), follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/admin/login"
        page = browser.get("/admin/login").text
        assert "expirou ou já foi usado" in page and "<script>" not in page
        assert browser.get("/admin/offers/bots", follow_redirects=False).status_code == 303

    with session_scope() as s:
        actions = s.scalars(select(AccessLog.action), execution_options=OPTS).all()
        assert {"app_web_session_issued", "app_web_session_used", "app_web_session_failed"} <= set(actions)


def test_web_session_link_expires(two_accounts):
    with client() as c:
        data = _link(c, login(c, "maria@cliente.com").json()["token"])
        with session_scope() as s:
            s.execute(update(WebLoginToken).values(expires_at=utcnow() - timedelta(seconds=1))
                      .execution_options(**OPTS))
    with client() as browser:
        assert browser.get(_path(data["url"]), follow_redirects=False).headers["location"] == "/admin/login"
        assert browser.get("/admin/app-login?t=wl_inventado", follow_redirects=False).headers["location"] == \
            "/admin/login"
        assert browser.get("/admin/app-login", follow_redirects=False).headers["location"] == "/admin/login"


@pytest.mark.parametrize("bad", [
    "https://evil.com/admin/", "//evil.com/admin/", "/admin//evil.com", "/admin\\evil", "/admin/\nSet-Cookie: x",
    "/administrador", "/", "/api/v1/me", "admin/", "/admin/../api", "/admin/ofertas\r", "", "/admin/" + "a" * 600,
    "javascript:alert(1)", "/admin/\tx",
])
def test_web_session_rejects_bad_next(two_accounts, bad):
    with client() as c:
        token = login(c, "maria@cliente.com").json()["token"]
        r = c.post("/api/v1/web-session", headers=auth(token), json={"next": bad})
        assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_next"


def test_web_session_accepts_panel_paths():
    for ok in ("/admin", "/admin/", "/admin/offers", "/admin/offers/bots/3?tab=flow", "/admin/ajuda"):
        assert web_login.valid_next(ok), ok


def test_web_session_link_of_one_account_never_logs_into_another(two_accounts):
    maria = two_accounts
    with client() as c:
        link_maria = _link(c, login(c, "maria@cliente.com").json()["token"])["url"]
        link_dono = _link(c, login(c, "dono").json()["token"])["url"]
    # navegador já logado como dono abre o link da Maria: vira a Maria (conta dela), nunca o contrário
    with client() as browser:
        tok = _csrf(browser, "/admin/login")
        browser.post("/admin/login", data={"username": "dono", "password": PASSWORD, "csrf_token": tok})
        assert "Bot do Dono" in browser.get("/admin/offers/bots").text
        browser.get(_path(link_maria))
        page = browser.get("/admin/offers/bots").text
        assert "Bot da Maria" in page and "Bot do Dono" not in page
        assert browser.get("/admin/platform").status_code == 403
    with client() as browser:
        browser.get(_path(link_dono))
        assert "Bot do Dono" in browser.get("/admin/offers/bots").text
    # a linha do link é da conta de quem pediu (a outra conta não enxerga)
    with session_scope() as s, tenancy.use_account(1):
        assert {r.account_id for r in s.scalars(select(WebLoginToken)).all()} == {1}
    with session_scope() as s, tenancy.use_account(maria):
        assert {r.account_id for r in s.scalars(select(WebLoginToken)).all()} == {maria}


def test_web_session_respects_suspended_account_and_inactive_user(two_accounts):
    maria = two_accounts
    with client() as c:
        link = _link(c, login(c, "maria@cliente.com").json()["token"])["url"]
        link2 = _link(c, login(c, "ajudante").json()["token"])["url"]
        with session_scope() as s:
            s.get(Account, maria).status = AccountStatus.SUSPENDED
    with client() as browser:
        assert browser.get(_path(link), follow_redirects=False).headers["location"] == "/admin/login"
        assert "desativado" in browser.get("/admin/login").text
        assert browser.get("/admin/offers/bots", follow_redirects=False).status_code == 303
    with session_scope() as s:
        s.get(Account, maria).status = AccountStatus.ACTIVE
        s.scalar(select(AdminUser).where(AdminUser.username == "ajudante"), execution_options=OPTS).is_active = False
    with client() as browser:
        assert browser.get(_path(link2), follow_redirects=False).headers["location"] == "/admin/login"


def test_web_session_needs_complete_signup(two_accounts):
    from tests.test_lgpd import terms_on

    with terms_on(), client() as c:
        token = login(c, "maria@cliente.com").json()["token"]
        r = c.post("/api/v1/web-session", headers=auth(token), json={"next": "/admin/"})
        assert r.status_code == 403 and r.json()["detail"]["code"] == "signup_required"


# --------------------------------------------------------------------------- #
# Pedido de exclusão pelo app
# --------------------------------------------------------------------------- #
def test_delete_request_from_app(two_accounts):
    maria = two_accounts
    with client() as c:
        h = auth(login(c, "maria@cliente.com").json()["token"])
        bad = c.post("/api/v1/account/delete-request", headers=h, json={"password": "errada-123"})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "invalid_password"
        ok = c.post("/api/v1/account/delete-request", headers=h, json={"password": PASSWORD})
        assert ok.status_code == 200 and ok.json()["account"]["deletion_requested_at"]
        assert ok.json()["user"]["username"] == "maria@cliente.com" and "plan" in ok.json()
        first = ok.json()["account"]["deletion_requested_at"]
        again = c.post("/api/v1/account/delete-request", headers=h, json={"password": PASSWORD}).json()
        assert again["account"]["deletion_requested_at"] == first
        # só a própria conta: a conta 1 não foi marcada
        with session_scope() as s:
            assert s.get(Account, 1).deletion_requested_at is None
            assert s.get(Account, maria).deletion_requested_at is not None
        # ajudante (não é o administrador principal) não pede nem cancela
        ha = auth(login(c, "ajudante").json()["token"])
        r = c.post("/api/v1/account/delete-request/cancel", headers=ha)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "forbidden"
        r = c.post("/api/v1/account/delete-request", headers=ha, json={"password": PASSWORD})
        assert r.status_code == 403 and r.json()["detail"]["code"] == "forbidden"
        done = c.post("/api/v1/account/delete-request/cancel", headers=h)
        assert done.status_code == 200 and done.json()["account"]["deletion_requested_at"] is None
        # conta principal da plataforma não pode
        hd = auth(login(c, "dono").json()["token"])
        r = c.post("/api/v1/account/delete-request", headers=hd, json={"password": PASSWORD})
        assert r.status_code == 403 and r.json()["detail"]["code"] == "forbidden"
    with session_scope() as s:
        actions = s.scalars(select(AccessLog.action), execution_options=OPTS).all()
        assert actions.count("account_deletion_requested") == 1 and "account_deletion_cancelled" in actions


def test_delete_request_with_incomplete_signup(two_accounts):
    from tests.test_lgpd import terms_on

    with terms_on(), client() as c:
        h = auth(login(c, "maria@cliente.com").json()["token"])
        assert c.get("/api/v1/dashboard", headers=h).status_code == 403
        ok = c.post("/api/v1/account/delete-request", headers=h, json={"password": PASSWORD})
        assert ok.status_code == 200 and ok.json()["account"]["deletion_requested_at"]
        assert ok.json()["signup"]["missing"]


# --------------------------------------------------------------------------- #
# Entrar com Apple
# --------------------------------------------------------------------------- #
def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def apple_token(sub="001234.abc", email="maria@cliente.com", aud=BUNDLE, exp_in=600, verified="true", kid="a1",
                iss="https://appleid.apple.com", key=None, private=False):
    claims = {"iss": iss, "aud": aud, "sub": sub, "iat": int(time.time()), "exp": int(time.time()) + exp_in}
    if email:
        claims.update(email=email, email_verified=verified, is_private_email="true" if private else "false")
    head = _b64(json.dumps({"alg": "RS256", "kid": kid}).encode())
    body = _b64(json.dumps(claims).encode())
    sig = (key or KEY).sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{_b64(sig)}"


def _jwks() -> dict:
    nums = KEY.public_key().public_numbers()
    to = lambda i: _b64(i.to_bytes((i.bit_length() + 7) // 8, "big"))  # noqa: E731
    return {"keys": [{"kty": "RSA", "kid": "a1", "alg": "RS256", "use": "sig", "n": to(nums.n), "e": to(nums.e)}]}


@contextmanager
def apple_configured():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if str(request.url) == apple_auth.KEYS_URL:
            return httpx.Response(200, json=_jwks())
        return httpx.Response(404)

    old = settings.apple_client_ids
    object.__setattr__(settings, "apple_client_ids", (BUNDLE,))
    apple_auth.transport = httpx.MockTransport(handler)
    apple_auth._keys_cache.update(at=0.0, keys={})
    try:
        yield calls
    finally:
        object.__setattr__(settings, "apple_client_ids", old)
        apple_auth.transport = None
        apple_auth._keys_cache.update(at=0.0, keys={})


def test_apple_verify_rejects_bad_tokens():
    with apple_configured() as calls:
        auds = (BUNDLE,)
        ident = apple_auth.verify_identity_token(apple_token(), auds)
        assert ident.sub == "001234.abc" and ident.email == "maria@cliente.com"
        apple_auth.verify_identity_token(apple_token(sub="x"), auds)
        assert len(calls) == 1                              # chaves em cache
        for bad in (apple_token(aud="outro.app"), apple_token(exp_in=-3600), apple_token(verified="false"),
                    apple_token(iss="https://accounts.google.com"), apple_token()[:-4] + "AAAA", "nao.e.jwt",
                    apple_token(key=OTHER_KEY), apple_token(sub="")):
            with pytest.raises(apple_auth.AppleAuthError):
                apple_auth.verify_identity_token(bad, auds)
        with pytest.raises(apple_auth.AppleAuthError):
            apple_auth.verify_identity_token(apple_token(kid="desconhecida"), auds)
        assert apple_auth.verify_identity_token(apple_token(email=None), auds).email == ""
        assert apple_config_flag()


def apple_config_flag() -> bool:
    with client() as c:
        return c.get("/api/v1/app/config").json()["features"]["apple_login"]


def test_apple_login_in_app(two_accounts):
    with client() as c:
        r = c.post("/api/v1/auth/apple", json={"identity_token": apple_token()})
        assert r.status_code == 503 and r.json()["detail"]["code"] == "apple_not_configured"
    with apple_configured(), client() as c:
        r = c.post("/api/v1/auth/apple", json={"identity_token": "lixo"})
        assert r.status_code == 401 and r.json()["detail"]["code"] == "apple_invalid"
        # 1º login: liga pelo mesmo e-mail e guarda o sub da Apple
        r = c.post("/api/v1/auth/apple", json={"identity_token": apple_token(), "device": "iPhone", "name": "Maria"})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["token"].startswith("ap_") and data["user"]["username"] == "maria@cliente.com"
        assert data["account"]["name"] == "Loja da Maria"
        with session_scope() as s:
            admin = s.scalar(select(AdminUser).where(AdminUser.username == "maria@cliente.com"), execution_options=OPTS)
            assert admin.apple_sub == "001234.abc"
        # depois vale pelo sub, mesmo sem e-mail ou com o relay privado
        r = c.post("/api/v1/auth/apple", json={"identity_token": apple_token(email=None)})
        assert r.status_code == 200 and r.json()["user"]["username"] == "maria@cliente.com"
        devices = c.get("/api/v1/devices", headers=auth(r.json()["token"])).json()["items"]
        assert any(d["method"] == "apple" for d in devices)
        r = c.post("/api/v1/auth/apple", json={"identity_token": apple_token(sub="999.zzz", email="x@privaterelay.appleid.com")})
        assert r.status_code == 401 and r.json()["detail"]["code"] == "apple_not_linked"
        # o mesmo e-mail de outra conta não "rouba" um acesso já ligado a outro sub
        r = c.post("/api/v1/auth/apple", json={"identity_token": apple_token(sub="outro.sub")})
        assert r.status_code == 401 and r.json()["detail"]["code"] == "apple_not_linked"


def test_apple_login_two_factor_and_suspended(two_accounts):
    maria = two_accounts
    secret = totp.new_secret()
    with session_scope() as s:
        admin = s.scalar(select(AdminUser).where(AdminUser.username == "maria@cliente.com"), execution_options=OPTS)
        admin.totp_secret, admin.totp_enabled = totp.store(secret), True
    with apple_configured(), client() as c:
        r = c.post("/api/v1/auth/apple", json={"identity_token": apple_token()})
        assert r.status_code == 401 and r.json()["detail"]["code"] == "2fa_required"
        r = c.post("/api/v1/auth/apple", json={"identity_token": apple_token(), "code": "000000"})
        assert r.json()["detail"]["code"] == "2fa_invalid"
        r = c.post("/api/v1/auth/apple", json={"identity_token": apple_token(),
                                               "code": totp._code(secret, totp.current_step())})
        assert r.status_code == 200
        with session_scope() as s:
            s.get(Account, maria).status = AccountStatus.SUSPENDED
        r = c.post("/api/v1/auth/apple", json={"identity_token": apple_token()})
        assert r.status_code == 401 and r.json()["detail"]["code"] == "apple_not_linked"
        assert "suspensa" in r.json()["detail"]["message"]


def test_signup_with_apple_private_relay():
    relay = "abc123@privaterelay.appleid.com"
    body = {"name": "Ana Souza", "phone": "(11) 91234-5678", "document": CPF, "accept_terms": True,
            "device": "iPhone de Ana", "apple_identity_token": apple_token(sub="000999.ana", email=relay,
                                                                            private=True)}
    with client() as c:
        assert c.post("/api/v1/auth/signup", json=body).json()["detail"]["code"] == "apple_not_configured"
    with apple_configured(), client() as c:
        r = c.post("/api/v1/auth/signup", json=body)
        assert r.status_code == 201, r.text
        assert r.json()["user"]["email"] == relay and r.json()["account"]["plan"] == "gratis"
        again = c.post("/api/v1/auth/apple", json={"identity_token": apple_token(sub="000999.ana", email=relay)})
        assert again.status_code == 200 and again.json()["account"]["id"] == r.json()["account"]["id"]
        # a mesma conta Apple não cria duas contas
        dup = c.post("/api/v1/auth/signup", json={**body, "document": "11.222.333/0001-81",
                                                  "apple_identity_token": apple_token(sub="000999.ana", email="b@x.com")})
        assert dup.status_code == 422 and dup.json()["detail"]["code"] == "signup_invalid"
        no_mail = c.post("/api/v1/auth/signup", json={**body, "apple_identity_token": apple_token(sub="1.x", email=None)})
        assert no_mail.status_code == 422
        assert c.post("/api/v1/auth/signup", json={**body, "id_token": "x"}).status_code == 422
        # a exclusão pelo app de quem só tem Apple pede a senha (criada em Minha conta no site), como no site
        h = auth(r.json()["token"])
        bad = c.post("/api/v1/account/delete-request", headers=h, json={"password": ""})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "invalid_password"
