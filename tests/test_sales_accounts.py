"""Bot de vendas POR CLIENTE: token e Mercado Pago de cada conta, aviso de pagamento por conta,
processo que liga/desliga os bots e isolamento entre contas."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from admin.auth import hash_password
from core import alert_service, settings_service, tenancy
from database import session_scope
from models import AccessType, Account, AdminUser, OfferBot, PaymentStatus, Plan, Subscription
from sales import account_config, payment_service
from sales.payments import get_payment_client

PASSWORD = "SenhaForte123"
TOKEN = "987654321:AAH-clienteDeVendasToken_abcdefghijk"


def _tg_handler(bot_id=987654321, username="LojaMariaVendasBot"):
    return httpx.MockTransport(lambda req: httpx.Response(
        200, json={"ok": True, "result": {"id": bot_id, "username": username, "first_name": "Loja"}}))


@pytest.fixture
def maria():
    with session_scope() as s:
        acc = Account(name="Loja da Maria", email="maria@cliente.com", plan="pro")
        s.add(acc)
        s.flush()
        s.add(AdminUser(account_id=acc.id, username="maria@cliente.com", email="maria@cliente.com",
                        password_hash=hash_password(PASSWORD), is_superuser=True))
        return acc.id


def _csrf(c, url):
    return re.search(r'name="csrf_token" value="([^"]+)"', c.get(url).text).group(1)


def _login(c, user="maria@cliente.com"):
    c.post("/admin/login", data={"username": user, "password": PASSWORD, "csrf_token": _csrf(c, "/admin/login")})


def test_config_falls_back_to_env_only_for_primary(maria):
    primary = account_config.for_account(account_id=1)
    assert primary.mp_access_token == "TEST-TOKEN" and primary.mp_webhook_secret == "test-webhook-secret"
    client = account_config.for_account(account_id=maria)
    assert not client.mp_access_token and not client.bot_ready
    assert client.webhook_url == f"https://exemplo.com.br/webhooks/mercadopago/{maria}"
    with session_scope() as s:
        settings_service.set_values(s, {"mp_access_token": "APP_USR-maria", "sales_bot_token": TOKEN},
                                    account_id=maria)
    client = account_config.for_account(account_id=maria)
    assert client.mp_access_token == "APP_USR-maria" and client.bot_id == 987654321
    with session_scope() as s:   # guardado criptografado
        from models import AppSetting
        raw = s.get(AppSetting, (maria, "mp_access_token"), execution_options={tenancy.ALL_ACCOUNTS: True})
        assert raw.is_secret and "maria" not in raw.value


def test_payment_client_uses_each_account_token(maria):
    with session_scope() as s:
        settings_service.set_values(s, {"mp_access_token": "APP_USR-maria"}, account_id=maria)
    proxy = get_payment_client()
    with tenancy.use_account(maria):
        assert proxy._current()._token == "APP_USR-maria"
    with tenancy.use_account(1):
        assert proxy._current()._token == "TEST-TOKEN"


def test_env_admins_only_in_primary_account(maria, monkeypatch):
    from config import settings
    object.__setattr__(settings, "admin_telegram_ids", frozenset({111}))
    try:
        with tenancy.use_account(1):
            assert 111 in alert_service.admin_ids()
        with tenancy.use_account(maria):
            assert 111 not in alert_service.admin_ids()
    finally:
        object.__setattr__(settings, "admin_telegram_ids", frozenset())


def test_sales_bot_page_and_plan_gate(maria):
    from admin.views import sales_bot as view
    from app import app

    view.telegram_transport = _tg_handler()
    try:
        with TestClient(app) as c:
            _login(c)
            page = c.get("/admin/sales-bot").text
            assert "1. Bot do Telegram" in page and f"/webhooks/mercadopago/{maria}" in page
            tok = _csrf(c, "/admin/sales-bot")
            r = c.post("/admin/sales-bot/token", data={"token": TOKEN, "csrf_token": tok})
            assert "@LojaMariaVendasBot conectado" in r.text
            bad = c.post("/admin/sales-bot/payments", data={"mp_access_token": "errado", "csrf_token": tok})
            assert "começa com APP_USR-" in bad.text
            c.post("/admin/sales-bot/payments", data={"mp_access_token": "APP_USR-123", "mp_webhook_secret": "seg",
                                                      "support": "@maria", "csrf_token": tok})
            cfg = account_config.for_account(account_id=maria)
            assert cfg.bot_username == "LojaMariaVendasBot" and cfg.payments_ready and cfg.webhook_ready
            assert "LojaMariaVendasBot" in c.get("/admin/").text          # menu mostra o @ do bot da conta

            with session_scope() as s:          # plano Grátis: vira convite para assinar
                s.get(Account, maria).plan = "gratis"
            page = c.get("/admin/sales-bot").text
            assert "Disponível no plano Pro" in page and "Vender pelo Telegram" in page
    finally:
        view.telegram_transport = None


def test_same_telegram_bot_cannot_be_used_twice(maria):
    from admin.views import sales_bot as view
    from app import app

    with tenancy.use_account(1), session_scope() as s:      # já é bot de ofertas na conta principal
        s.add(OfferBot(name="Ofertas", telegram_id=987654321))
    view.telegram_transport = _tg_handler()
    try:
        with TestClient(app) as c:
            _login(c)
            r = c.post("/admin/sales-bot/token", data={"token": TOKEN, "csrf_token": _csrf(c, "/admin/sales-bot")})
            assert "já está em uso" in r.text
        assert not account_config.for_account(account_id=maria).bot_ready
    finally:
        view.telegram_transport = None


def _sign(secret, data_id, request_id, ts="1704908010"):
    manifest = f"id:{data_id};request-id:{request_id};ts:{ts};"
    return f"ts={ts},v1=" + hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()


def test_webhook_per_account(maria, fake_client):
    from app import app
    from sales.user_service import register_telegram_user

    with session_scope() as s:
        settings_service.set_values(s, {"mp_access_token": "APP_USR-maria", "mp_webhook_secret": "segredo-maria"},
                                    account_id=maria)
    with tenancy.use_account(maria):
        with session_scope() as s:
            plan = Plan(name="VIP Maria", slug="vip", price=Decimal("9.90"), access_type=AccessType.ONE_TIME)
            s.add(plan)
            s.flush()
            plan_id = plan.id
        user = register_telegram_user(telegram_id=777, username="comprador", first_name="Rui", last_name=None,
                                      language_code="pt-br", source=None)
        payment_service.create_pix_checkout(user.telegram_id, plan_id, fake_client)
    pid = next(iter(fake_client.payments))
    fake_client.set_status(pid, PaymentStatus.APPROVED)
    body = {"type": "payment", "data": {"id": pid}}
    app.dependency_overrides[get_payment_client] = lambda: fake_client
    try:
        with TestClient(app) as c:
            url = f"/webhooks/mercadopago/{maria}?data.id={pid}&type=payment"
            # assinado com o segredo da conta principal: recusado na conta da Maria
            bad = c.post(url, json=body, headers={"x-signature": _sign("test-webhook-secret", pid, "r1"),
                                                  "x-request-id": "r1"})
            assert bad.status_code == 401
            ok = c.post(url, json=body, headers={"x-signature": _sign("segredo-maria", pid, "r2"),
                                                 "x-request-id": "r2"})
            assert ok.status_code == 200 and ok.text == "granted"
            assert c.post("/webhooks/mercadopago/99999", json=body).status_code == 404
    finally:
        app.dependency_overrides.clear()
    with tenancy.use_account(maria), session_scope() as s:
        assert s.scalar(select(func.count(Subscription.id))) == 1
    with tenancy.use_account(1), session_scope() as s:
        assert s.scalar(select(func.count(Subscription.id))) == 0       # nada vazou para a conta principal


class FakeApp:
    def __init__(self, token, account_id):
        self.token, self.account_id, self.post_init = token, account_id, None
        self.running = False
        self.updater = self

    async def initialize(self):
        pass

    async def start(self):
        self.running = True

    async def start_polling(self, **_):
        pass

    async def stop(self):
        self.running = False

    async def shutdown(self):
        pass


def test_runtime_starts_and_stops_bots_per_account(maria):
    import sales_bot

    started = []

    def factory(token, account_id):
        app = FakeApp(token, account_id)
        started.append(app)
        return app

    rt = sales_bot.SalesRuntime(app_factory=factory)
    asyncio.run(rt.sync())
    assert rt.apps == {}                                        # ninguém com token (o .env dos testes é vazio)
    with session_scope() as s:
        settings_service.set_values(s, {"sales_bot_token": TOKEN}, account_id=maria)
    asyncio.run(rt.sync())
    assert list(rt.apps) == [maria] and started[-1].account_id == maria and started[-1].running
    asyncio.run(rt.sync())
    assert len(started) == 1                                     # mesmo token: não reinicia
    with session_scope() as s:
        s.get(Account, maria).plan = "gratis"                     # plano sem bot de vendas: desliga
    asyncio.run(rt.sync())
    assert rt.apps == {} and not started[-1].running


def test_updates_are_handled_inside_the_bot_account(maria):
    from telegram.ext import TypeHandler

    import sales_bot

    app = sales_bot.build_application("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", maria)
    seen = []

    async def capture(update, context):
        seen.append(tenancy.current_account_id())

    app.add_handler(TypeHandler(object, capture), group=-1)
    app._initialized = True          # sem chamar o Telegram (initialize faria getMe)

    async def run():
        with tenancy.use_account(None):
            await app.process_update(object())
    asyncio.run(run())
    assert seen == [maria]
