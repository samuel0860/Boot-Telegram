"""Limite de tentativas: login do app, 2FA, /web-session, esqueci a senha e link do app.

A resposta de um bloqueio é a mesma para e-mail que existe e que não existe (não revela quem tem conta).
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from admin import totp
from admin.auth import APP_LINK_MAX_FAILURES, TWOFA_MAX_PER_ACCOUNT, TWOFA_MAX_PER_IP, hash_password
from config import settings
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import AccessLog, AdminUser

PASSWORD = "SenhaForte123"
MAX = settings.admin_max_failed_logins


@pytest.fixture
def owner():
    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="dono", email="dono@loja.com", password_hash=hash_password(PASSWORD),
                        is_superuser=True))


@pytest.fixture
def c():
    from app import app

    with TestClient(app) as client:
        yield client


def login(c, username="dono", password=PASSWORD, **extra):
    return c.post("/api/v1/auth/login", json={"username": username, "password": password, "device": "Pixel 8",
                                              **extra})


def _detail(r):
    return r.status_code, r.json()["detail"]


def test_wrong_password_blocks_by_ip_and_name_and_is_uniform(owner, c):
    for _ in range(MAX):
        assert login(c, password="errada-123").status_code == 401
        assert login(c, username="fantasma@x.com", password="errada-123").status_code == 401
    known = login(c, password="errada-123")
    unknown = login(c, username="fantasma@x.com", password="errada-123")
    assert _detail(known) == _detail(unknown)                       # mesma resposta: não revela a conta
    assert "Muitas tentativas" in known.json()["detail"]["message"]
    # bloqueado também para a senha certa, mas só para este nome neste IP
    assert "Muitas tentativas" in login(c).json()["detail"]["message"]


def test_block_is_per_name_not_per_ip_for_other_names(owner, c):
    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="outra", email="outra@loja.com",
                        password_hash=hash_password(PASSWORD), is_superuser=True))
    for _ in range(MAX):
        login(c, password="errada-123")
    assert login(c, username="outra@loja.com").status_code == 200   # outro nome no mesmo IP segue liberado


def test_failures_from_another_ip_do_not_block_the_owner(owner, c):
    for _ in range(MAX):
        login(c, password="errada-123")
    with session_scope() as s:
        s.execute(AccessLog.__table__.update().values(ip_address="203.0.113.9"))
    assert login(c).status_code == 200


def test_two_factor_attempts_are_limited(owner, c):
    secret = totp.new_secret()
    with session_scope() as s:
        admin = s.scalar(select(AdminUser).where(AdminUser.username == "dono"))
        admin.totp_secret, admin.totp_enabled = totp.store(secret), True
    for _ in range(TWOFA_MAX_PER_IP):
        assert login(c, code="000000").json()["detail"]["code"] == "2fa_invalid"
    r = login(c, code=totp._code(secret, totp.current_step()))       # nem o código certo passa agora
    assert r.status_code == 429 and r.json()["detail"]["code"] == "too_many_attempts"


def test_two_factor_account_cap_across_ips(owner, c):
    secret = totp.new_secret()
    with session_scope() as s:
        admin = s.scalar(select(AdminUser).where(AdminUser.username == "dono"))
        admin.totp_secret, admin.totp_enabled = totp.store(secret), True
        for i in range(TWOFA_MAX_PER_ACCOUNT):
            s.add(AccessLog(action="admin_2fa_failed", admin_user_id=admin.id, ip_address=f"198.51.100.{i}"))
    r = login(c, code=totp._code(secret, totp.current_step()))
    assert r.status_code == 429


def test_web_session_is_rate_limited(owner, c):
    token = login(c).json()["token"]
    h = {"Authorization": f"Bearer {token}"}
    from api.v1 import WEB_SESSION_PER_MINUTE

    for _ in range(WEB_SESSION_PER_MINUTE):
        assert c.post("/api/v1/web-session", json={"next": "/admin/"}, headers=h).status_code == 200
    r = c.post("/api/v1/web-session", json={"next": "/admin/"}, headers=h)
    assert r.status_code == 429 and r.json()["detail"]["code"] == "too_many_attempts"


def test_forgot_is_uniform_and_limited_per_account(owner, c, monkeypatch):
    from core import mailer

    sent = []
    monkeypatch.setattr(mailer, "send", lambda *a, **k: sent.append(a[0]))
    known = c.post("/api/v1/auth/forgot", json={"email": "dono@loja.com"})
    unknown = c.post("/api/v1/auth/forgot", json={"email": "fantasma@x.com"})
    assert known.status_code == unknown.status_code == 202 and known.json() == unknown.json()
    for _ in range(4):
        assert c.post("/api/v1/auth/forgot", json={"email": "dono@loja.com"}).status_code == 202
    assert sent.count("dono@loja.com") == 3                          # a partir do 4º pedido não manda mais e-mail


def test_app_link_failures_are_limited_by_ip(c):
    for _ in range(APP_LINK_MAX_FAILURES + 5):
        c.get("/admin/app-login?t=wl_inventado", follow_redirects=False)
    with session_scope() as s:
        n = s.scalar(select(func.count(AccessLog.id)).where(AccessLog.action == "app_web_session_failed"),
                     execution_options={ALL_ACCOUNTS: True})
    assert n == APP_LINK_MAX_FAILURES                                # as demais nem chegam a consultar o link
