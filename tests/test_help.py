"""Guia rápido: progresso real da conta e passo a passo (BotFather, Shopee, Mercado Livre...)."""
from __future__ import annotations

import re

from fastapi.testclient import TestClient

from admin.auth import hash_password
from core import settings_service, tenancy
from database import session_scope
from models import Account, AdminUser, OfferBot, OfferTarget, TargetChannel

PASSWORD = "SenhaForte123"


def _account(plan="gratis"):
    with session_scope() as s:
        acc = Account(name="Loja da Ana", email="ana@cliente.com", plan=plan)
        s.add(acc)
        s.flush()
        s.add(AdminUser(account_id=acc.id, username="ana@cliente.com", email="ana@cliente.com",
                        password_hash=hash_password(PASSWORD), is_superuser=True))
        return acc.id


def _login(c):
    tok = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/admin/login").text).group(1)
    c.post("/admin/login", data={"username": "ana@cliente.com", "password": PASSWORD, "csrf_token": tok})


def _done(page: str) -> str:
    return re.search(r'<span class="hint">(\d+ de \d+)</span>', page).group(1)


def test_guide_follows_account_progress():
    from app import app

    acc = _account()
    with TestClient(app) as c:
        _login(c)
        page = c.get("/admin/ajuda").text
        assert _done(page) == "0 de 6"
        for anchor in ("botfather", "shopee", "mercadolivre", "canal", "problemas"):
            assert f'id="{anchor}"' in page
        assert "/newbot" in page and "Open API" in page and "meli.la" in page
        assert "3 posts por dia" in page                    # plano Grátis mostra o limite
        assert 'id="whatsapp"' not in page                  # Grátis não tem WhatsApp
        assert "Guia rápido" in c.get("/admin/").text       # está no menu

        with session_scope() as s:
            settings_service.set_values(s, {"shopee_app_id": "183", "shopee_secret": "seg"}, account_id=acc)
        with tenancy.use_account(acc), session_scope() as s:
            bot = OfferBot(name="Achadinhos", telegram_username="achadinhos_bot")
            s.add(bot)
            s.flush()
            s.add(OfferTarget(bot_id=bot.id, channel=TargetChannel.TELEGRAM, target_id="@achadinhos", name="Canal"))
            bot_id = bot.id
        page = c.get("/admin/ajuda").text
        assert _done(page) == "4 de 6"
        assert f"/admin/offers/bots/{bot_id}?tab=fluxo" in page       # próximo passo: ligar o bot


def test_guide_isolated_between_accounts():
    from app import app

    with tenancy.use_account(1), session_scope() as s:     # a conta principal já tem bot ligado
        s.add(OfferBot(name="Bot da plataforma", is_active=True, telegram_username="plataforma_bot"))
    _account(plan="pro")
    with TestClient(app) as c:
        _login(c)
        page = c.get("/admin/ajuda").text
        assert _done(page) == "0 de 6" and 'id="whatsapp"' in page
