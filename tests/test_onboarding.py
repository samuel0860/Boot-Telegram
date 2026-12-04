"""Primeiros passos do cliente novo (painel e API), telas vazias e limpeza do QR Code do PIX."""
from __future__ import annotations

import re
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from admin.auth import hash_password
from core import retention_service
from core.audit import utcnow
from database import session_scope
from models import AdminUser, Payment, PaymentStatus
from offers import onboarding
from offers.overview import Step
from sales import payment_service
from tests.fakes import make_bot

PASSWORD = "SenhaForte123"


def _ov(bot_id: int, *steps: Step):
    return SimpleNamespace(bot=SimpleNamespace(id=bot_id), steps=list(steps))


def _steps(token=False, target=False, store=False, active=False, whatsapp=False) -> list[Step]:
    return [Step("Token do Telegram cadastrado", token, "/admin/offers/bots/1?tab=telegram", key="telegram_token"),
            Step("Canal ou grupo do Telegram", target, "/admin/offers/bots/1?tab=telegram", key="telegram_target"),
            Step("Loja ligada com a conta configurada", store, "/admin/offers/bots/1?tab=busca", key="store"),
            Step("WhatsApp conectado com grupos", whatsapp, "/admin/offers/bots/1?tab=whatsapp", optional=True,
                 key="whatsapp"),
            Step("Bot ligado", active, "/admin/offers/bots/1", key="active")]


# --------------------------------------------------------------------------- #
# A lógica (uma função só)
# --------------------------------------------------------------------------- #
def test_without_bots_the_first_step_is_creating_one():
    o = onboarding.build([])
    assert [s.key for s in o.steps] == ["create_bot", "store", "telegram_token", "telegram_target", "active"]
    assert (o.done, o.total, o.missing, o.percent, o.bot_id) == (0, 5, 5, 0, None)
    assert o.next.key == "create_bot" and o.next.href == "/admin/offers/bots"


def test_uses_the_most_advanced_bot_and_ignores_optional_steps():
    a = _ov(1, *_steps(token=True))
    b = _ov(2, *_steps(token=True, target=True, store=True))          # falta só ligar
    o = onboarding.build([a, b])
    assert o.bot_id == 2 and (o.done, o.total, o.missing) == (3, 4, 1) and o.percent == 80
    assert [s.key for s in o.steps] == ["telegram_token", "telegram_target", "store", "active"]   # sem o WhatsApp
    assert o.next.key == "active"


def test_store_step_points_to_the_store_credentials_and_others_to_the_bot():
    o = onboarding.build([_ov(1, *_steps())])
    hrefs = {s.key: s.href for s in o.steps}
    assert hrefs["store"] == "/admin/offers/settings" and hrefs["telegram_token"].endswith("?tab=telegram")


def test_disappears_when_a_bot_is_ready():
    assert onboarding.build([_ov(1, *_steps()), _ov(2, *_steps(True, True, True, True))]) is None


# --------------------------------------------------------------------------- #
# Painel e API
# --------------------------------------------------------------------------- #
@pytest.fixture
def panel():
    from app import app

    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="dono", password_hash=hash_password(PASSWORD), is_superuser=True))
    with TestClient(app) as c:
        token = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/admin/login").text).group(1)
        r = c.post("/admin/login", data={"username": "dono", "password": PASSWORD, "csrf_token": token},
                   follow_redirects=False)
        assert r.status_code == 303 or r.status_code == 302
        yield c


def test_dashboard_card_for_a_new_account(panel):
    page = panel.get("/admin/").text
    assert "Faltam 5 de 5 para seu bot começar a postar" in page
    assert "Continuar: Criar seu primeiro bot" in page and 'role="progressbar"' in page


def test_dashboard_card_follows_the_bot(panel):
    bot_id = make_bot()
    page = panel.get("/admin/").text
    m = re.search(r"Faltam (\d) de (\d) para seu bot começar a postar", page)
    assert m and int(m.group(1)) >= 1 and m.group(2) == "4"          # token e loja ainda faltam
    assert f"/admin/offers/bots/{bot_id}?tab=telegram" in page


def test_api_steps_have_stable_keys(panel):
    make_bot()
    r = panel.post("/api/v1/auth/login", json={"username": "dono", "password": PASSWORD, "device": "teste"})
    token = r.json()["token"]
    item = panel.get("/api/v1/bots", headers={"Authorization": f"Bearer {token}"}).json()["items"][0]
    keys = [s["key"] for s in item["setup"]["steps"]]
    assert keys == ["telegram_token", "telegram_target", "store", "whatsapp", "active"]
    detail = panel.get(f"/api/v1/bots/{item['id']}", headers={"Authorization": f"Bearer {token}"}).json()
    assert [s["key"] for s in detail["setup"]["steps"]] == keys


def test_login_accepts_email_or_username_label():
    from app import app

    with TestClient(app) as c:
        assert ">E-mail ou usuário</label>" in c.get("/admin/login").text


def test_empty_screens_have_one_big_action(panel):
    page = panel.get("/admin/offers/bots").text
    assert "Nenhum bot de promoção ainda." in page and "Criar meu primeiro bot" in page
    orders = panel.get("/admin/orders").text
    assert "Nenhum pedido ainda." in orders and "Ver o bot de vendas" in orders and "<table" not in orders
    bot_id = make_bot()
    assert "Buscar ofertas agora" in panel.get(f"/admin/offers?bot={bot_id}").text


# --------------------------------------------------------------------------- #
# Banco pequeno: imagem do QR Code do PIX
# --------------------------------------------------------------------------- #
def test_retention_clears_old_pix_qr_images_only_when_not_pending(catalog, user, fake_client):
    old = utcnow() - timedelta(days=retention_service.PIX_QR_DAYS + 5)
    done = payment_service.create_pix_checkout(user.telegram_id, catalog["monthly"], fake_client)
    pending = payment_service.create_pix_checkout(user.telegram_id, catalog["pack"], fake_client)
    pid = next(p for p, d in fake_client.payments.items() if d["external_reference"] == done.order_public_id)
    fake_client.set_status(pid, PaymentStatus.APPROVED)
    payment_service.reconcile_order(done.order_public_id, fake_client)
    with session_scope() as s:
        rows = s.scalars(select(Payment).order_by(Payment.id)).all()
        assert all(p.pix_qr_code_base64 for p in rows)
        by_status = {p.status: p for p in rows}
        by_status[PaymentStatus.APPROVED].created_at = old
        pend = [p for p in rows if p.status == PaymentStatus.PENDING]
        pend[0].created_at = old                      # pendente e antiga: o QR ainda pode ser reenviado
        old_pending_id = pend[0].id
    result = retention_service.purge_old_records()
    assert result.pix_qr == 1
    with session_scope() as s:
        rows = {p.id: p for p in s.scalars(select(Payment)).all()}
        approved = next(p for p in rows.values() if p.status == PaymentStatus.APPROVED)
        assert approved.pix_qr_code_base64 is None and approved.pix_qr_code            # copia e cola continua
        assert rows[old_pending_id].pix_qr_code_base64
        assert all(p.pix_qr_code_base64 for p in rows.values() if p.id != approved.id)
    assert pending
