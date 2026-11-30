"""API do app: login por senha/Google, 2FA, token por aparelho e isolamento entre contas."""
from __future__ import annotations

import base64
import json
import re
import time
from contextlib import contextmanager
from decimal import Decimal

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization  # noqa: F401
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
from sqlalchemy import select

from admin import totp
from admin.auth import hash_password
from config import settings
from core import google_auth, tenancy
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import Account, AdminUser, ApiToken
from tests.fakes import make_bot

PASSWORD = "SenhaForte123"
WEB_ID, APP_ID = "web-client.apps.googleusercontent.com", "android-client.apps.googleusercontent.com"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def google_token(sub="g-123", email="dono@loja.com", aud=APP_ID, nonce=None, exp_in=600, verified=True, kid="k1"):
    claims = {"iss": "https://accounts.google.com", "aud": aud, "sub": sub, "email": email,
              "email_verified": verified, "iat": int(time.time()), "exp": int(time.time()) + exp_in, "name": "Dono"}
    if nonce:
        claims["nonce"] = nonce
    head = _b64(json.dumps({"alg": "RS256", "kid": kid, "typ": "JWT"}).encode())
    body = _b64(json.dumps(claims).encode())
    sig = KEY.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{_b64(sig)}"


def _jwks() -> dict:
    nums = KEY.public_key().public_numbers()
    to = lambda i: _b64(i.to_bytes((i.bit_length() + 7) // 8, "big"))  # noqa: E731
    return {"keys": [{"kty": "RSA", "kid": "k1", "alg": "RS256", "n": to(nums.n), "e": to(nums.e)}]}


@contextmanager
def google_configured(id_token_for_code: str | None = None):
    """Liga o login com Google (settings é imutável: troca e devolve) e simula a rede do Google."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/certs"):
            return httpx.Response(200, json=_jwks())
        if request.url.path == "/token":
            return httpx.Response(200, json={"id_token": id_token_for_code, "access_token": "x"})
        return httpx.Response(404)

    old = {k: getattr(settings, k) for k in ("google_client_id", "google_client_secret", "google_app_client_ids")}
    object.__setattr__(settings, "google_client_id", WEB_ID)
    object.__setattr__(settings, "google_client_secret", "segredo")
    object.__setattr__(settings, "google_app_client_ids", (APP_ID,))
    google_auth.transport = httpx.MockTransport(handler)
    google_auth._keys_cache.update(at=0.0, keys={})
    from admin.common import templates
    templates.env.globals["google_login"] = True
    try:
        yield
    finally:
        for k, v in old.items():
            object.__setattr__(settings, k, v)
        google_auth.transport = None
        templates.env.globals["google_login"] = settings.google_login_enabled


@pytest.fixture
def owner():
    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="dono", email="dono@loja.com", password_hash=hash_password(PASSWORD),
                        is_superuser=True))
    return make_bot("Bot da Conta 1", telegram=("@canal1",))


def client():
    from app import app
    return TestClient(app)


def login(c, username="dono", password=PASSWORD, **extra):
    return c.post("/api/v1/auth/login", json={"username": username, "password": password, "device": "Pixel 8",
                                              **extra})


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_password_login_and_endpoints(owner):
    with client() as c:
        assert c.get("/api/v1/me").status_code == 401
        bad = login(c, password="errada-123")
        assert bad.status_code == 401 and bad.json()["detail"]["code"] == "invalid_credentials"

        r = login(c)
        assert r.status_code == 200, r.text
        data = r.json()
        token = data["token"]
        assert token.startswith("ap_") and data["user"]["username"] == "dono" and data["account"]["id"] == 1
        h = auth(token)
        assert c.get("/api/v1/me", headers=h).json()["user"]["is_superuser"] is True

        dash = c.get("/api/v1/dashboard", headers=h).json()
        assert dash["bots_total"] == 1 and dash["earned_30d"] == "0.00" and dash["shopee_connected"] is False
        assert len(dash["daily"]) == 30
        fin = c.get("/api/v1/finance?period=7", headers=h).json()
        assert fin["period"] == "7" and fin["total"] == "0.00" and len(fin["daily"]) == 7
        assert c.get("/api/v1/finance?period=xx", headers=h).status_code == 422

        bots = c.get("/api/v1/bots", headers=h).json()["items"]
        assert [b["name"] for b in bots] == ["Bot da Conta 1"] and bots[0]["telegram_targets"] == 1
        off = c.post(f"/api/v1/bots/{owner}/toggle", headers=h).json()
        assert off == {"id": owner, "is_active": False}
        assert c.get("/api/v1/offers", headers=h).json()["bot_id"] == owner

        devices = c.get("/api/v1/devices", headers=h).json()["items"]
        assert devices[0]["device"] == "Pixel 8" and devices[0]["current"] is True
        assert c.post("/api/v1/auth/logout", headers=h).status_code == 204
        assert c.get("/api/v1/me", headers=h).status_code == 401


def test_token_is_stored_hashed_and_bearer_only(owner):
    with client() as c:
        token = login(c).json()["token"]
        with session_scope() as s:
            row = s.scalar(select(ApiToken), execution_options={ALL_ACCOUNTS: True})
            assert token not in row.token_hash and len(row.token_hash) == 64
        # o cookie do painel não serve para a API
        c.cookies.set("tv_admin_session", "qualquer")
        assert c.get("/api/v1/me").status_code == 401
        assert c.get("/api/v1/me", headers={"Authorization": "Bearer ap_inventado"}).status_code == 401


def test_two_factor_required(owner):
    secret = totp.new_secret()
    with session_scope() as s:
        admin = s.scalar(select(AdminUser).where(AdminUser.username == "dono"))
        admin.totp_secret, admin.totp_enabled = totp.store(secret), True
    with client() as c:
        r = login(c)
        assert r.status_code == 401 and r.json()["detail"]["code"] == "2fa_required"
        assert login(c, code="000000").json()["detail"]["code"] == "2fa_invalid"
        ok = login(c, code=totp._code(secret, totp.current_step()))
        assert ok.status_code == 200 and ok.json()["user"]["totp_enabled"] is True


def test_each_account_sees_only_its_data(owner):
    with session_scope() as s:
        acc = Account(name="Loja da Maria", plan="pro")
        s.add(acc)
        s.flush()
        s.add(AdminUser(account_id=acc.id, username="maria", password_hash=hash_password(PASSWORD),
                        is_superuser=True))
        other = acc.id
    with tenancy.use_account(other):
        maria_bot = make_bot("Bot da Maria", telegram=("@maria",))
    with client() as c:
        h = auth(login(c, "maria").json()["token"])
        assert [b["name"] for b in c.get("/api/v1/bots", headers=h).json()["items"]] == ["Bot da Maria"]
        assert c.get("/api/v1/dashboard", headers=h).json()["bots_total"] == 1
        # o bot da conta 1 não existe para a Maria
        assert c.post(f"/api/v1/bots/{owner}/toggle", headers=h).status_code == 404
        assert c.get(f"/api/v1/offers?bot={owner}", headers=h).status_code == 404
        assert c.get(f"/api/v1/offers?bot={maria_bot}", headers=h).json()["bot_id"] == maria_bot


def test_suspended_account_loses_app_access(owner):
    with client() as c:
        h = auth(login(c).json()["token"])
        assert c.get("/api/v1/me", headers=h).status_code == 200
        with session_scope() as s:
            from models import AccountStatus
            s.get(Account, 1).status = AccountStatus.SUSPENDED
        assert c.get("/api/v1/me", headers=h).status_code == 401


def test_google_verify_rejects_bad_tokens():
    with google_configured():
        auds = {APP_ID}
        assert google_auth.verify_id_token(google_token(), auds).email == "dono@loja.com"
        for bad in (google_token(aud="outro-app"), google_token(exp_in=-3600), google_token(verified=False),
                    google_token()[:-4] + "AAAA", "nao.e.jwt", google_token(kid="desconhecida")):
            with pytest.raises(google_auth.GoogleAuthError):
                google_auth.verify_id_token(bad, auds)
        with pytest.raises(google_auth.GoogleAuthError):
            google_auth.verify_id_token(google_token(nonce="a"), auds, nonce="b")


def test_google_login_in_app(owner):
    with google_configured(), client() as c:
        # liga pelo mesmo e-mail verificado e guarda o identificador do Google
        r = c.post("/api/v1/auth/google", json={"id_token": google_token(), "device": "iPhone"})
        assert r.status_code == 200, r.text
        assert r.json()["user"]["google_email"] == "dono@loja.com"
        with session_scope() as s:
            assert s.scalar(select(AdminUser.google_sub).where(AdminUser.username == "dono")) == "g-123"
        # depois disso vale pelo identificador, mesmo se o e-mail mudar
        assert c.post("/api/v1/auth/google", json={"id_token": google_token(email="novo@gmail.com")}).status_code == 200
        r = c.post("/api/v1/auth/google", json={"id_token": google_token(sub="g-999", email="estranho@gmail.com")})
        assert r.status_code == 401 and r.json()["detail"]["code"] == "google_not_linked"
    with client() as c:
        r = c.post("/api/v1/auth/google", json={"id_token": google_token()})
        assert r.status_code == 503   # sem GOOGLE_CLIENT_ID


def _csrf(c, url):
    return re.search(r'name="csrf_token" value="([^"]+)"', c.get(url).text).group(1)


def test_google_on_the_website_link_login_and_devices(owner):
    with client() as c:
        tok = _csrf(c, "/admin/login")
        c.post("/admin/login", data={"username": "dono", "password": PASSWORD, "csrf_token": tok})
        assert "Conectar conta Google" not in c.get("/admin/account").text   # não configurado

    with google_configured() as _, client() as c:
        page = c.get("/admin/login").text
        assert "Entrar com Google" in page
        tok = _csrf(c, "/admin/login")
        c.post("/admin/login", data={"username": "dono", "password": PASSWORD, "csrf_token": tok})
        assert "Conectar conta Google" in c.get("/admin/account").text

        # conectar: vai ao Google com state/nonce e volta no callback
        r = c.get("/admin/login/google?mode=link", follow_redirects=False)
        loc = httpx.URL(r.headers["location"])
        assert loc.host == "accounts.google.com" and loc.params["client_id"] == WEB_ID
        assert loc.params["redirect_uri"] == "https://exemplo.com.br/admin/login/google/callback"
        state, nonce = loc.params["state"], loc.params["nonce"]
        assert "expirou" in c.get("/admin/login/google/callback?code=abc&state=errado").text   # state errado
        r = c.get("/admin/login/google?mode=link", follow_redirects=False)
        loc = httpx.URL(r.headers["location"])
        google_auth.transport = httpx.MockTransport(lambda req: httpx.Response(200, json=_jwks()) if
                                                    req.url.path.endswith("/certs") else httpx.Response(200, json={
                                                        "id_token": google_token(sub="g-site", email="outro@gmail.com",
                                                                                 aud=WEB_ID, nonce=loc.params["nonce"])}))
        page = c.get(f"/admin/login/google/callback?code=abc&state={loc.params['state']}").text
        assert "Google conectado" in page and "outro@gmail.com" in page
        assert state and nonce

        # aparelho do app aparece em Minha conta e dá para desconectar
        token = login(c).json()["token"]
        page = c.get("/admin/account").text
        assert "Pixel 8" in page
        token_id = re.search(r"/admin/account/devices/(\d+)/revoke", page).group(1)
        c.post(f"/admin/account/devices/{token_id}/revoke", data={"csrf_token": _csrf(c, "/admin/account")})
        assert c.get("/api/v1/me", headers=auth(token)).status_code == 401

        # sair e entrar de novo pelo Google (sem 2FA)
        c.post("/admin/logout", data={"csrf_token": _csrf(c, "/admin/account")})
        r = c.get("/admin/login/google", follow_redirects=False)
        loc = httpx.URL(r.headers["location"])
        google_auth.transport = httpx.MockTransport(lambda req: httpx.Response(200, json=_jwks()) if
                                                    req.url.path.endswith("/certs") else httpx.Response(200, json={
                                                        "id_token": google_token(sub="g-site", email="outro@gmail.com",
                                                                                 aud=WEB_ID, nonce=loc.params["nonce"])}))
        home = c.get(f"/admin/login/google/callback?code=abc&state={loc.params['state']}")
        assert str(home.url).endswith("/admin/") and "Olá" in home.text


def test_password_change_ends_app_sessions(owner):
    with client() as c:
        token = login(c).json()["token"]
        tok = _csrf(c, "/admin/login")
        c.post("/admin/login", data={"username": "dono", "password": PASSWORD, "csrf_token": tok})
        c.post("/admin/password", data={"current_password": PASSWORD, "new_password": "OutraSenha456",
                                        "csrf_token": _csrf(c, "/admin/account")})
        assert c.get("/api/v1/me", headers=auth(token)).status_code == 401


def test_money_format():
    from api.v1 import money
    assert money(Decimal("14.3")) == "14.30" and money(None) is None
