"""Push do app (FCM): registro do token, troca de dono, envio, token inválido e modo dormente."""
from __future__ import annotations

import json

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select

from admin.auth import hash_password
from config import settings
from core import push, tenancy
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import Account, AdminUser, ApiToken
from tests.test_api import PASSWORD, auth, client, login, owner  # noqa: F401  (owner é fixture)

TOKEN_A = "fcm-token-aparelho-A-" + "a" * 40
TOKEN_B = "fcm-token-aparelho-B-" + "b" * 40
PEM = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


class FakeGoogle:
    """Simula o OAuth do Google e o FCM. `reply` decide a resposta do envio, por token."""

    def __init__(self, reply=None):
        self.reply = reply or {}
        self.sent: list[dict] = []
        self.oauth_calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            self.oauth_calls += 1
            assert b"jwt-bearer" in request.content
            return httpx.Response(200, json={"access_token": "ya29.fake", "expires_in": 3600})
        assert request.url.path == "/v1/projects/meu-projeto/messages:send"
        assert request.headers["authorization"] == "Bearer ya29.fake"
        message = json.loads(request.content)["message"]
        self.sent.append(message)
        status = self.reply.get(message["token"], 200)
        if status == 404:
            return httpx.Response(404, json={"error": {"status": "NOT_FOUND", "details": [
                {"errorCode": "UNREGISTERED"}]}})
        if status == 500:
            return httpx.Response(500, json={"error": {"status": "INTERNAL"}})
        return httpx.Response(200, json={"name": "projects/meu-projeto/messages/1"})


@pytest.fixture
def firebase(tmp_path, monkeypatch):
    path = tmp_path / "firebase.json"
    path.write_text(json.dumps({"project_id": "meu-projeto", "client_email": "sa@meu-projeto.iam.gserviceaccount.com",
                                "private_key": PEM, "token_uri": "https://oauth2.googleapis.com/token"}))
    old = settings.firebase_credentials_file
    object.__setattr__(settings, "firebase_credentials_file", str(path))
    fake = FakeGoogle()
    monkeypatch.setattr(push, "client_factory", lambda: httpx.Client(transport=httpx.MockTransport(fake.handler)))
    push._cred_cache.clear()
    push._token_cache.clear()
    yield fake
    object.__setattr__(settings, "firebase_credentials_file", old)
    push._cred_cache.clear()
    push._token_cache.clear()


def _tokens(account_id=None):
    with tenancy.unscoped(), session_scope() as s:
        rows = s.scalars(select(ApiToken).order_by(ApiToken.id), execution_options={ALL_ACCOUNTS: True}).all()
        return [(r.admin_user_id, r.push_token, r.push_platform) for r in rows
                if account_id is None or r.account_id == account_id]


def _second_account():
    with session_scope() as s:
        acc = Account(name="Loja da Maria", plan="pro")
        s.add(acc)
        s.flush()
        s.add(AdminUser(account_id=acc.id, username="maria", password_hash=hash_password(PASSWORD), is_superuser=True))
        return acc.id


def test_register_requires_login_and_validates(owner):  # noqa: F811
    with client() as c:
        assert c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "android"}).status_code == 401
        h = auth(login(c).json()["token"])
        assert c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "windows"}, headers=h).status_code == 422
        assert c.post("/api/v1/push/register", json={"token": "curto", "platform": "ios"}, headers=h).status_code == 422
        assert c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "android"}, headers=h).status_code == 204
        assert [t[1:] for t in _tokens()] == [(TOKEN_A, "android")]
        # registrar de novo troca o token do mesmo aparelho (o FCM renova de tempos em tempos)
        assert c.post("/api/v1/push/register", json={"token": TOKEN_B, "platform": "android"}, headers=h).status_code == 204
        assert [t[1] for t in _tokens()] == [TOKEN_B]


def test_token_moves_to_the_newest_device_and_account(owner):  # noqa: F811
    maria = _second_account()
    with client() as c:
        h1 = auth(login(c).json()["token"])
        h2 = auth(login(c, "maria").json()["token"])
        c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "ios"}, headers=h1)
        # o mesmo aparelho entra com outra conta: o token passa para ela e sai da primeira
        assert c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "ios"}, headers=h2).status_code == 204
        assert [t[1] for t in _tokens(1)] == [None]
        assert [t[1] for t in _tokens(maria)] == [TOKEN_A]


def test_unregister_and_logout_stop_the_push(owner):  # noqa: F811
    with client() as c:
        h = auth(login(c).json()["token"])
        c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "android"}, headers=h)
        # outro administrador não consegue apagar o token alheio
        assert c.request("DELETE", "/api/v1/push/register", json={"token": TOKEN_A}, headers=h).status_code == 204
        assert [t[1] for t in _tokens()] == [None]
        c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "android"}, headers=h)
        assert c.post("/api/v1/auth/logout", headers=h).status_code == 204
        assert [t[1] for t in _tokens()] == [None]


def test_dormant_without_credentials(owner):  # noqa: F811
    assert settings.firebase_credentials_file == "" and push.enabled() is False
    assert push.send(TOKEN_A, "t", "b") == "off"
    assert push.notify_alerts(["⚠️ <b>Bot</b>: parou"], 1, "offers:1") == 0
    with client() as c:
        h = auth(login(c).json()["token"])
        assert c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "android"}, headers=h).status_code == 204
        assert c.post("/api/v1/push/test", headers=h).json() == {"enabled": False, "sent": 0}


def test_bad_credentials_file_is_dormant(tmp_path):
    bad = tmp_path / "x.json"
    bad.write_text("não é json")
    old = settings.firebase_credentials_file
    object.__setattr__(settings, "firebase_credentials_file", str(bad))
    push._cred_cache.clear()
    try:
        assert push.enabled() is False
        object.__setattr__(settings, "firebase_credentials_file", str(tmp_path / "nao-existe.json"))
        assert push.enabled() is False
    finally:
        object.__setattr__(settings, "firebase_credentials_file", old)
        push._cred_cache.clear()


def test_push_test_sends_only_to_my_devices(owner, firebase):  # noqa: F811
    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="ajudante", email="aj@loja.com", password_hash=hash_password(PASSWORD)))
    with client() as c:
        h = auth(login(c).json()["token"])
        h2 = auth(login(c, "ajudante").json()["token"])
        c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "android"}, headers=h)
        c.post("/api/v1/push/register", json={"token": TOKEN_B, "platform": "ios"}, headers=h2)
        assert c.post("/api/v1/push/test", headers=h).json() == {"enabled": True, "sent": 1}
    assert [m["token"] for m in firebase.sent] == [TOKEN_A]
    msg = firebase.sent[0]
    assert msg["notification"]["title"] == settings.app_name and msg["data"] == {"type": "test", "route": "/home"}
    assert firebase.oauth_calls == 1


def test_alert_becomes_plain_push_with_route(owner, firebase):  # noqa: F811
    with client() as c:
        h = auth(login(c).json()["token"])
        c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "android"}, headers=h)
    sent = push.notify_alerts(["🛑 <b>Meu &amp; Bot</b>: Shopee está fora do ar.\nTenta de novo sozinho."], 1, "offers:7")
    assert sent == 1
    msg = firebase.sent[-1]
    assert msg["notification"]["body"] == "🛑 Meu & Bot: Shopee está fora do ar. Tenta de novo sozinho."
    assert msg["data"] == {"type": "offers", "route": "/bots/7"}
    assert push.route_for("sales") == ("sales", "/home") and push.route_for("platform") == ("platform", "/home")


def test_team_alert_only_reaches_superusers_of_the_account(owner, firebase):  # noqa: F811
    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="ajudante", email="aj@loja.com", password_hash=hash_password(PASSWORD)))
    with client() as c:
        c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "android"},
               headers=auth(login(c).json()["token"]))
        c.post("/api/v1/push/register", json={"token": TOKEN_B, "platform": "android"},
               headers=auth(login(c, "ajudante").json()["token"]))
    assert push.notify_alerts(["fila parada"], 1, "platform", only_superusers=True) == 1
    assert [m["token"] for m in firebase.sent] == [TOKEN_A]


def test_unregistered_token_is_deleted_and_errors_are_swallowed(owner, firebase):  # noqa: F811
    with client() as c:
        h = auth(login(c).json()["token"])
        c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "android"}, headers=h)
        h2 = auth(login(c).json()["token"])
        c.post("/api/v1/push/register", json={"token": TOKEN_B, "platform": "android"}, headers=h2)
    firebase.reply = {TOKEN_A: 404, TOKEN_B: 500}
    assert push.notify_account(1, "t", "b", "x") == 0
    assert sorted(t[1] or "" for t in _tokens()) == ["", TOKEN_B]    # só o desconhecido foi apagado; o erro 500 não apaga


def test_revoked_or_expired_devices_get_nothing(owner, firebase):  # noqa: F811
    with client() as c:
        h = auth(login(c).json()["token"])
        c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "android"}, headers=h)
        device_id = c.get("/api/v1/devices", headers=h).json()["items"][0]["id"]
        c.delete(f"/api/v1/devices/{device_id}", headers=h)
    assert push.notify_account(1, "t", "b", "x") == 0 and firebase.sent == []


def test_network_failure_never_raises(owner, firebase, monkeypatch):  # noqa: F811
    with client() as c:
        c.post("/api/v1/push/register", json={"token": TOKEN_A, "platform": "android"},
               headers=auth(login(c).json()["token"]))

    def boom(request):
        raise httpx.ConnectError("sem rede")

    monkeypatch.setattr(push, "client_factory", lambda: httpx.Client(transport=httpx.MockTransport(boom)))
    push._token_cache.clear()
    assert push.notify_account(1, "t", "b", "x") == 0
