"""Painel de saúde da equipe: fila parada, buscas falhando, lojas fora do ar e WhatsApp caído (só leitura)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from admin.auth import hash_password
from core import alert_service, health, settings_service
from core.audit import utcnow
from core.tenancy import unscoped
from database import session_scope
from models import Account, AdminUser, OfferPost
from tests.fakes import make_bot, make_post

PASSWORD = "SenhaForte123"


def _beat():
    alert_service.heartbeat(alert_service.OFFERS_HEARTBEAT)


def _report():
    with session_scope() as s, unscoped():
        return health.build(s)


def _set_state(bot_id, **state):
    from models import OfferBot

    with session_scope() as s:
        bot = s.get(OfferBot, bot_id)
        bot.state = {**(bot.state or {}), **state}


def test_all_clear_when_process_alive_and_nothing_wrong():
    _beat()
    make_bot()
    r = _report()
    assert r["status"] == "ok" and r["totals"]["issues"] == 0
    assert r["processes"]["offers"]["online"] is True


def test_process_without_heartbeat_is_a_failure_and_alerts_the_team():
    r = _report()
    assert r["status"] == "fail" and r["processes"]["offers"]["online"] is False
    assert any(k == "offers_process" for k, _ in health.team_problems(r))


def test_stalled_queue_is_reported_per_customer():
    _beat()
    bot = make_bot("Bot Lento")
    make_post(bot, "MLB1")
    make_post(bot, "MLB2")
    with session_scope() as s:
        for p in s.query(OfferPost).all():
            p.queued_at = utcnow() - timedelta(minutes=health.QUEUE_STALE_MIN + 20)
    r = _report()
    q = r["stalled_queues"]
    assert len(q) == 1 and q[0]["bot"] == "Bot Lento" and q[0]["queued"] == 2 and q[0]["account"] == "Conta principal"
    assert r["status"] == "warn"
    assert any(k == f"queue_{bot}" and "Bot Lento" in m for k, m in health.team_problems(r))


def test_fresh_queue_is_not_stalled():
    _beat()
    bot = make_bot()
    make_post(bot, "MLB1")
    assert _report()["stalled_queues"] == []


def test_failing_and_stuck_cycles_and_stores_down():
    _beat()
    failing = make_bot("Falhando")
    now = utcnow().isoformat()
    _set_state(failing, last_run_at=now, last_result={"ok": False, "summary": "Shopee: erro", "stores_down": ["shopee"]})
    stuck = make_bot("Parado", config={"src_mercadolivre": "1", "categories": "MLB1000", "interval_minutes": "10"})
    _set_state(stuck, last_run_at=(utcnow() - timedelta(hours=3)).isoformat(), last_result={"ok": True})
    from tests.fakes import configure_ml

    configure_ml()
    r = _report()
    by_bot = {f["bot"]: f for f in r["failing_cycles"]}
    assert by_bot["Falhando"]["stuck"] is False and "Shopee" in by_bot["Falhando"]["summary"]
    assert by_bot["Parado"]["stuck"] is True and by_bot["Parado"]["minutes_since"] >= 180
    assert r["stores_down"] == [{"store": "shopee", "name": "Shopee", "bots": [failing]}]
    keys = {k for k, _ in health.team_problems(r)}
    assert {"store_shopee", f"cycle_{failing}", f"cycle_{stuck}"} <= keys


def test_whatsapp_down_uses_the_state_saved_by_the_offers_process():
    _beat()
    down = make_bot("WA caído", config={"wa_enabled": "1"})
    ok = make_bot("WA ok", config={"wa_enabled": "1"})
    old = make_bot("WA velho", config={"wa_enabled": "1"})
    now = utcnow()
    _set_state(down, wa_state="close", wa_checked_at=now.isoformat())
    _set_state(ok, wa_state="open", wa_checked_at=now.isoformat())
    _set_state(old, wa_state="close", wa_checked_at=(now - timedelta(hours=2)).isoformat())   # dado velho não vale
    r = _report()
    assert [w["bot"] for w in r["whatsapp_down"]] == ["WA caído"] and r["whatsapp_down"][0]["state"] == "close"
    assert any(k == f"wa_{down}" for k, _ in health.team_problems(r))


def test_inactive_bots_are_ignored():
    _beat()
    bot = make_bot("Desligado", active=False)
    make_post(bot, "MLB1")
    with session_scope() as s:
        for p in s.query(OfferPost).all():
            p.queued_at = utcnow() - timedelta(hours=5)
    assert _report()["totals"]["active_bots"] == 0 and _report()["stalled_queues"] == []


# --------------------------------------------------------------------------- #
# Acesso: só a equipe da plataforma
# --------------------------------------------------------------------------- #
def _login(c, email):
    return c.post("/api/v1/auth/login", json={"username": email, "password": PASSWORD, "device": "t"}).json()["token"]


def test_endpoint_is_platform_only():
    from app import app

    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="equipe", email="equipe@x.com", password_hash=hash_password(PASSWORD),
                        is_superuser=True))
        other = Account(name="Cliente", email="c@x.com", plan="gratis")
        s.add(other)
        s.flush()
        s.add(AdminUser(account_id=other.id, username="cli", email="cli@x.com", password_hash=hash_password(PASSWORD),
                        is_superuser=True))
    _beat()
    with TestClient(app) as c:
        h = {"Authorization": "Bearer " + _login(c, "equipe@x.com")}
        r = c.get("/api/v1/platform/health", headers=h)
        assert r.status_code == 200 and r.json()["status"] == "ok" and "stalled_queues" in r.json()
        assert c.get("/api/v1/platform/health").status_code == 401
        hc = {"Authorization": "Bearer " + _login(c, "cli@x.com")}
        assert c.get("/api/v1/platform/health", headers=hc).status_code == 403


def test_health_page_renders_for_the_platform_team():
    import re

    from app import app

    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="equipe", email="equipe@x.com", password_hash=hash_password(PASSWORD),
                        is_superuser=True))
    _beat()
    make_bot("Bot Visível")
    with TestClient(app) as c:
        token = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/admin/login").text).group(1)
        c.post("/admin/login", data={"username": "equipe@x.com", "password": PASSWORD, "csrf_token": token})
        r = c.get("/admin/platform/health")
        assert r.status_code == 200 and "Saúde da plataforma" in r.text and "tudo certo" in r.text
