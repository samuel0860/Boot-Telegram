"""Endereço do painel por cliente: /admin/<código>/... (Sqids). Só discrição; a sessão continua mandando."""
from __future__ import annotations

import re
from contextlib import contextmanager

from fastapi.testclient import TestClient

from admin.auth import hash_password
from config import settings
from core import account_code
from database import session_scope
from models import Account, AdminUser

PASSWORD = "SenhaForte123"


@contextmanager
def code_on():
    object.__setattr__(settings, "admin_path_code", True)
    try:
        yield
    finally:
        object.__setattr__(settings, "admin_path_code", False)


def client():
    return TestClient(__import__("app").app)


def _account(email):
    with session_scope() as s:
        acc = Account(name="Loja", email=email, plan="gratis")
        s.add(acc)
        s.flush()
        s.add(AdminUser(account_id=acc.id, username=email, email=email, password_hash=hash_password(PASSWORD),
                        is_superuser=True))
        return acc.id


def _login(c, email):
    token = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/admin/login").text).group(1)
    return c.post("/admin/login", data={"username": email, "password": PASSWORD, "csrf_token": token})


def test_code_roundtrip_and_rejects_garbage():
    for n in (1, 2, 57, 123456):
        code = account_code.encode(n)
        assert len(code) >= 10 and account_code.decode(code) == n
    for bad in ("", "offers", "categories", "abc", "x" * 10, "../../etc", "acd15d15qf"):
        assert account_code.decode(bad) is None


def test_login_lands_on_the_client_path_and_links_carry_the_code():
    acc = _account("um@email.com")
    code = account_code.encode(acc)
    with code_on(), client() as c:
        r = _login(c, "um@email.com")
        assert str(r.url).endswith(f"/admin/{code}/")
        html = r.text
        assert f'href="/admin/{code}/billing"' in html
        assert 'action="/admin/logout"' in html or "/admin/logout" in html
        assert f"/admin/{code}/logout" not in html                       # telas sem conta ficam sem código
        page = c.get(f"/admin/{code}/billing")
        assert page.status_code == 200 and "Meu plano" in page.text
        assert f'action="/admin/{code}/billing/checkout"' in page.text or "Assinatura em breve" in page.text


def test_old_links_redirect_keeping_the_query_and_other_accounts_get_404():
    acc = _account("dois@email.com")
    code = account_code.encode(acc)
    with code_on(), client() as c:
        _login(c, "dois@email.com")
        r = c.get("/admin/billing/retorno?order_nsu=abc&slug=s", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == f"/admin/{code}/billing/retorno?order_nsu=abc&slug=s"
        other = account_code.encode(acc + 1000)
        assert c.get(f"/admin/{other}/billing").status_code == 404


def test_logged_out_goes_to_login_and_login_pages_have_no_code():
    acc = _account("tres@email.com")
    code = account_code.encode(acc)
    with code_on(), client() as c:
        r = c.get(f"/admin/{code}/billing")
        assert str(r.url).endswith("/admin/login")
        assert c.get("/admin/forgot").status_code == 200
