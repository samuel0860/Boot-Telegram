"""API do app: Lojas e APIs, Estatísticas, Histórico, Minha conta e Acessos (com isolamento entre contas)."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from admin import totp
from admin.auth import hash_password
from core import settings_service, tenancy
from core.audit import log_event, utcnow
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import AccessLog, Account, AdminUser, OfferStatus
from tests.fakes import make_bot, make_post
from tests.test_api import PASSWORD, auth, client, google_configured, google_token, login

API = "/api/v1"


@pytest.fixture
def owner():
    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="dono", email="dono@loja.com", password_hash=hash_password(PASSWORD),
                        is_superuser=True))
    return make_bot("Bot da Conta 1", telegram=("@canal1",))


@pytest.fixture
def maria():
    """Outra conta (cliente), com o próprio administrador principal."""
    with session_scope() as s:
        acc = Account(name="Loja da Maria", plan="pro")
        s.add(acc)
        s.flush()
        s.add(AdminUser(account_id=acc.id, username="maria", email="maria@loja.com",
                        password_hash=hash_password(PASSWORD), is_superuser=True))
        return acc.id


def _operator(account_id=1, username="operador"):
    with session_scope() as s:
        s.add(AdminUser(account_id=account_id, username=username, password_hash=hash_password(PASSWORD)))


def _h(c, username="dono", **extra):
    r = login(c, username, **extra)
    assert r.status_code == 200, r.text
    return auth(r.json()["token"])


def _values(account_id):
    with session_scope() as s:
        return settings_service.get_all(s, account_id)


def _logs(action):
    with session_scope() as s:
        return s.scalars(select(AccessLog).where(AccessLog.action == action),
                         execution_options={ALL_ACCOUNTS: True}).all()


# --------------------------------------------------------------------------- #
# Lojas e APIs
# --------------------------------------------------------------------------- #
def test_stores_list_fields_and_never_return_secrets(owner):
    with session_scope() as s:
        settings_service.set_values(s, {"ml_app_id": "123456", "ml_secret_key": "segredo-ml-ABCD"})
    with client() as c:
        h = _h(c)
        r = c.get(f"{API}/stores", headers=h)
        assert r.status_code == 200, r.text
        data = r.json()
        assert "segredo-ml-ABCD" not in r.text
        assert data["can_edit"] is True
        assert [s["key"] for s in data["items"]] == ["mercadolivre", "shopee", "amazon", "tiktok", "aliexpress"]
        ml = data["items"][0]
        assert ml["status"] == "configured" and ml["configured"] is True
        app_id, secret = ml["fields"]
        assert app_id == {**app_id, "key": "ml_app_id", "value": "123456", "type": "text", "keyboard": "number"}
        assert secret["type"] == "secret" and secret["value"] is None and secret["saved"] is True
        assert secret["mask"].endswith("ABCD") and secret["mask"].startswith("•")
        amazon = data["items"][2]
        assert {o["value"] for o in amazon["fields"][3]["options"]} == {"3.1", "2.1"}
        tiktok = data["items"][3]
        assert tiktok["status"] == "not_configured" and tiktok["actions"]["connect"] is False
        assert tiktok["oauth"]["redirect_uri"] == "https://exemplo.com.br/admin/offers/tiktok/callback"


def test_store_save_only_sent_fields_and_validation(owner):
    with client() as c:
        h = _h(c)
        bad = c.post(f"{API}/stores/shopee", headers=h, json={"shopee_app_id": "abc", "outro": "x"})
        assert bad.status_code == 422
        d = bad.json()["detail"]
        assert d["code"] == "invalid" and {e["field"] for e in d["errors"]} == {"shopee_app_id", "outro"}
        assert c.post(f"{API}/stores/nada", headers=h, json={}).json()["detail"]["code"] == "not_found"
        notjson = c.post(f"{API}/stores/shopee", headers=h, json=["x"])
        assert notjson.status_code == 422 and notjson.json()["detail"]["code"] == "invalid"

        ok = c.post(f"{API}/stores/shopee", headers=h, json={"shopee_app_id": "183", "shopee_secret": "senha-1234"})
        assert ok.status_code == 200 and ok.json()["store"]["status"] == "configured"
        assert "senha-1234" not in ok.text
        # só o App ID: a senha continua; segredo vazio também mantém
        c.post(f"{API}/stores/shopee", headers=h, json={"shopee_app_id": "999", "shopee_secret": ""})
        v = _values(1)
        assert v["shopee_app_id"] == "999" and v["shopee_secret"] == "senha-1234"

        r = c.post(f"{API}/stores/amazon", headers=h, json={"amazon_partner_tag": "errado"})
        assert r.status_code == 422 and r.json()["detail"]["errors"][0]["field"] == "amazon_partner_tag"
        r = c.post(f"{API}/stores/tiktok", headers=h, json={"tiktok_auth_url": "http://inseguro"})
        assert r.status_code == 422 and "https://" in r.json()["detail"]["message"]
    log = _logs("store_credentials_saved")[-1]
    assert log.details["via"] == "app" and log.details["store"] == "shopee" and log.account_id == 1


def test_operator_sees_status_but_cannot_change(owner):
    _operator()
    with session_scope() as s:
        settings_service.set_values(s, {"shopee_app_id": "183", "shopee_secret": "senha-1234"})
    with client() as c:
        h = _h(c, "operador")
        data = c.get(f"{API}/stores", headers=h).json()
        assert data["can_edit"] is False and data["items"][1]["status"] == "configured"
        assert data["items"][1]["fields"][0]["value"] is None and not data["items"][1]["actions"]["save"]
        for method, path, body in (("post", "/stores/shopee", {"shopee_app_id": "1"}), ("post", "/stores/shopee/test", None),
                                   ("post", "/stores/tiktok/connect", None), ("get", "/admins", None),
                                   ("post", "/admins", {"username": "x", "password": "y"}),
                                   ("put", "/account/alerts", {"alerts_enabled": True}),
                                   ("patch", "/account/data", {"name": "X"})):
            r = c.request(method.upper(), API + path, headers=h, json=body)
            assert r.status_code == 403 and r.json()["detail"]["code"] == "forbidden", (path, r.text)
        assert c.get(f"{API}/account", headers=h).json()["alerts"] is None


class _FakeShopee:
    def __init__(self, cfg=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def test_connection(self):
        return [("Autenticação (AppID + Senha)", True, "assinatura aceita"), ("Busca de ofertas", False, "0 produtos")]


def test_store_test_connection(owner, monkeypatch):
    from admin.views import offers as views

    monkeypatch.setattr(views, "shopee_client_factory", _FakeShopee)
    with client() as c:
        r = c.post(f"{API}/stores/shopee/test", headers=_h(c))
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ok"] is False and data["results"][0] == {"step": "Shopee · Autenticação (AppID + Senha)",
                                                             "ok": True, "detail": "assinatura aceita"}


def test_tiktok_connect_by_site_or_code_and_disconnect(owner, monkeypatch):
    from admin.views import offers as views
    from tests.test_offers_tiktok import KEY, SECRET, FakeTikTok

    fake = FakeTikTok()
    monkeypatch.setattr(views, "tiktok_transport", fake.transport)
    with client() as c:
        h = _h(c)
        assert c.post(f"{API}/stores/tiktok/connect", headers=h).json()["detail"]["code"] == "tiktok_not_configured"
        saved = c.post(f"{API}/stores/tiktok", headers=h, json={
            "tiktok_app_key": KEY, "tiktok_app_secret": SECRET,
            "tiktok_auth_url": "https://services.tiktokshop.com/open/authorize?service_id=99"}).json()
        assert saved["store"]["status"] == "app_saved" and saved["store"]["actions"]["connect"] is True

        # 1) pelo site: o link entra logado e segue para a autorização do TikTok
        go = c.post(f"{API}/stores/tiktok/connect", headers=h).json()
        assert go["url"].startswith("https://exemplo.com.br/admin/app-login?t=wl_")
        site = c.get(go["url"].removeprefix("https://exemplo.com.br"), follow_redirects=False)
        assert site.headers["location"] == "/admin/offers/tiktok/connect"
        tt = c.get("/admin/offers/tiktok/connect", follow_redirects=False)
        assert tt.headers["location"].startswith("https://services.tiktokshop.com/open/authorize?service_id=99&state=")

        # 2) plano B: o app manda o código (ou o endereço inteiro)
        bad = c.post(f"{API}/stores/tiktok/code", headers=h, json={"code": "ruim"})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "tiktok_failed"
        ok = c.post(f"{API}/stores/tiktok/code", headers=h,
                    json={"code": "https://exemplo.com.br/admin/offers/tiktok/callback?code=CODE-1&state=x"})
        assert ok.status_code == 200, ok.text
        store = ok.json()["store"]
        assert store["status"] == "connected" and store["oauth"]["account_name"] == "criador.teste"
        assert "REFRESH-1" not in ok.text and _values(1)["tiktok_refresh_token"] == "REFRESH-1"

        off = c.post(f"{API}/stores/tiktok/disconnect", headers=h).json()
        assert off["store"]["status"] == "app_saved" and _values(1)["tiktok_refresh_token"] == ""


def test_stores_are_isolated_between_accounts(owner, maria):
    with session_scope() as s:
        settings_service.set_values(s, {"shopee_app_id": "111", "shopee_secret": "senha-dono-1"})
    with client() as c:
        h = _h(c, "maria")
        shopee = c.get(f"{API}/stores", headers=h).json()["items"][1]
        assert shopee["status"] == "not_configured" and shopee["fields"][0]["value"] == ""
        c.post(f"{API}/stores/shopee", headers=h, json={"shopee_app_id": "222", "shopee_secret": "senha-maria"})
    assert _values(1)["shopee_app_id"] == "111" and _values(1)["shopee_secret"] == "senha-dono-1"
    assert _values(maria)["shopee_app_id"] == "222"


# --------------------------------------------------------------------------- #
# Estatísticas
# --------------------------------------------------------------------------- #
def test_stats_and_shopee_report(owner, monkeypatch):
    from admin.views import offers as views
    from tests.test_offers_shopee import configure_shopee
    from tests.test_shopee_report import FakeReport

    make_post(owner, "MLB1", status=OfferStatus.POSTED, posted_at=utcnow(), discount_pct=40)
    make_post(owner, "MLB2", status=OfferStatus.POSTED, posted_at=utcnow(), discount_pct=20, wa_sent_at=utcnow())
    with client() as c:
        h = _h(c)
        r = c.get(f"{API}/stats?days=7", headers=h)
        assert r.status_code == 200, r.text
        s = r.json()
        assert s["days"] == 7 and s["periods"] == [7, 30, 90] and len(s["daily"]) == 7
        assert s["totals"] == {"telegram": 2, "whatsapp": 1, "avg_discount": 30, "suspicious": 0}
        assert s["daily"][-1]["by_store"] == {"mercadolivre": 2}
        assert s["by_store"][0] == {"key": "mercadolivre", "label": "Mercado Livre", "count": 2, "pct": 100.0}
        assert s["by_bot"][0]["label"] == "Bot da Conta 1" and s["top"][0]["discount_pct"] == 40
        assert s["shopee"] is None
        assert c.get(f"{API}/stats?bot={owner}", headers=h).json()["by_bot"] is None
        assert c.get(f"{API}/stats?days=12", headers=h).json()["days"] == 30
        refresh = c.post(f"{API}/stats/shopee-refresh", headers=h)
        assert refresh.status_code == 409 and refresh.json()["detail"]["code"] == "shopee_not_configured"

        configure_shopee()
        monkeypatch.setattr(views, "shopee_client_factory", FakeReport().factory())
        shopee = c.get(f"{API}/stats?days=7", headers=h).json()["shopee"]
        assert shopee["available"] is True and shopee["period"]["commission"] == "16.30"
        assert shopee["period"]["orders"] == 3 and shopee["today"]["orders"] == 2
        assert shopee["period"]["groups"][0] == {"bot": "Bot da Conta 1", "channel": "Telegram", "hour": "20h",
                                                 "orders": 1, "commission": "9.50"}
        monkeypatch.setattr(views, "shopee_client_factory", FakeReport(fail=True).factory())
        fail = c.post(f"{API}/stats/shopee-refresh?days=7", headers=h)
        assert fail.status_code == 502 and fail.json()["detail"]["code"] == "shopee_report_failed"
        monkeypatch.setattr(views, "shopee_client_factory", FakeReport().factory())
        ok = c.post(f"{API}/stats/shopee-refresh?days=7", headers=h)
        assert ok.status_code == 200 and ok.json()["shopee"]["period"]["commission"] == "16.30"


def test_stats_of_another_account_bot_is_not_found(owner, maria):
    with client() as c:
        h = _h(c, "maria")
        assert c.get(f"{API}/stats?bot={owner}", headers=h).status_code == 404
        assert c.get(f"{API}/stats", headers=h).json()["bots"] == []


# --------------------------------------------------------------------------- #
# Histórico
# --------------------------------------------------------------------------- #
def test_history_paginates_filters_and_is_isolated(owner, maria):
    with session_scope() as s:
        for i in range(55):
            log_event(s, "teste_um", n=i)
        log_event(s, "teste_dois")
    with tenancy.use_account(maria), session_scope() as s:
        log_event(s, "segredo_da_maria")
    with client() as c:
        h = _h(c)
        page1 = c.get(f"{API}/history", headers=h).json()
        assert page1["page"] == 1 and len(page1["items"]) == 50 and page1["pages"] >= 2
        assert "segredo_da_maria" not in page1["actions"] and "teste_dois" in page1["actions"]
        only = c.get(f"{API}/history?action=teste_um&page=2", headers=h).json()
        assert only["total"] == 55 and len(only["items"]) == 5 and only["items"][-1]["details"] == {"n": 0}

        hm = _h(c, "maria")
        theirs = c.get(f"{API}/history", headers=hm).json()
        assert "segredo_da_maria" in theirs["actions"] and "teste_um" not in theirs["actions"]
        assert c.get(f"{API}/history?action=teste_um", headers=hm).json()["total"] == 0


# --------------------------------------------------------------------------- #
# Minha conta
# --------------------------------------------------------------------------- #
def test_change_password_ends_other_app_sessions_only(owner):
    with client() as c:
        h1, h2 = _h(c), _h(c)
        wrong = c.post(f"{API}/account/password", headers=h1,
                       json={"current_password": "errada-123", "new_password": "OutraSenha456"})
        assert wrong.status_code == 422 and wrong.json()["detail"]["code"] == "invalid_password"
        weak = c.post(f"{API}/account/password", headers=h1, json={"current_password": PASSWORD, "new_password": "curta"})
        assert weak.json()["detail"]["code"] == "weak_password"
        missing = c.post(f"{API}/account/password", headers=h1, json={})
        assert missing.status_code == 422 and missing.json()["detail"]["code"] == "invalid"
        assert {e["field"] for e in missing.json()["detail"]["errors"]} == {"current_password", "new_password"}

        ok = c.post(f"{API}/account/password", headers=h1,
                    json={"current_password": PASSWORD, "new_password": "OutraSenha456"})
        assert ok.status_code == 200 and ok.json()["app_sessions_ended"] == 1
        assert c.get(f"{API}/me", headers=h1).status_code == 200
        assert c.get(f"{API}/me", headers=h2).status_code == 401
        assert login(c, password="OutraSenha456").status_code == 200
    assert _logs("admin_password_changed")[-1].details["via"] == "app"


def test_two_factor_setup_confirm_and_disable(owner, maria):
    with client() as c:
        h = _h(c)
        setup = c.post(f"{API}/account/2fa/setup", headers=h).json()
        assert setup["otpauth_uri"].startswith("otpauth://totp/") and f"secret={setup['secret']}" in setup["otpauth_uri"]
        secret = setup["secret"]
        wrong = c.post(f"{API}/account/2fa/confirm", headers=h, json={"setup_token": setup["setup_token"], "code": "000000"})
        assert wrong.status_code == 422 and wrong.json()["detail"]["code"] == "2fa_invalid"
        # o token de configuração é do acesso que pediu
        hm = _h(c, "maria")
        stolen = c.post(f"{API}/account/2fa/confirm", headers=hm,
                        json={"setup_token": setup["setup_token"], "code": totp._code(secret, totp.current_step())})
        assert stolen.json()["detail"]["code"] == "setup_expired"
        forged = c.post(f"{API}/account/2fa/confirm", headers=h, json={"setup_token": "lixo", "code": "123456"})
        assert forged.json()["detail"]["code"] == "setup_expired"

        ok = c.post(f"{API}/account/2fa/confirm", headers=h,
                    json={"setup_token": setup["setup_token"], "code": totp._code(secret, totp.current_step())})
        assert ok.status_code == 200 and ok.json()["account"]["two_factor"]["enabled"] is True
        assert c.post(f"{API}/account/2fa/setup", headers=h).json()["detail"]["code"] == "2fa_already_enabled"
        assert login(c).json()["detail"]["code"] == "2fa_required"

        nxt = totp._code(secret, totp.current_step() + 1)
        bad = c.post(f"{API}/account/2fa/disable", headers=h, json={"password": "errada-123", "code": nxt})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "invalid_password_or_code"
        off = c.post(f"{API}/account/2fa/disable", headers=h, json={"password": PASSWORD, "code": nxt})
        assert off.status_code == 200 and off.json()["account"]["two_factor"]["enabled"] is False
        assert login(c).status_code == 200
    assert {log.details["via"] for log in _logs("admin_2fa_enabled") + _logs("admin_2fa_disabled")} == {"app"}


def test_google_link_and_unlink(owner, maria):
    with client() as c:
        h = _h(c)
        assert c.post(f"{API}/account/google", headers=h, json={"id_token": "x"}).json()["detail"]["code"] \
            == "google_not_configured"
    with google_configured(), client() as c:
        h = _h(c)
        bad = c.post(f"{API}/account/google", headers=h, json={"id_token": "x.y.z"})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "google_invalid"
        ok = c.post(f"{API}/account/google", headers=h, json={"id_token": google_token(sub="g-app", email="eu@gmail.com")})
        assert ok.status_code == 200, ok.text
        assert ok.json()["account"]["google"] == {"available": True, "linked": True, "email": "eu@gmail.com"}
        taken = c.post(f"{API}/account/google", headers=_h(c, "maria"),
                       json={"id_token": google_token(sub="g-app", email="eu@gmail.com")})
        assert taken.status_code == 409 and taken.json()["detail"]["code"] == "google_in_use"
        assert c.post(f"{API}/auth/google", json={"id_token": google_token(sub="g-app", email="eu@gmail.com"),
                                                  "device": "x"}).status_code == 200
        off = c.delete(f"{API}/account/google", headers=h)
        assert off.json()["account"]["google"]["linked"] is False


def test_account_data_alerts_and_telegram(owner, maria):
    with session_scope() as s:
        settings_service.set_values(s, {"tg_admin_ids": "[111, 222]"})
    with client() as c:
        h = _h(c)
        acc = c.get(f"{API}/account", headers=h).json()
        assert acc["user"]["username"] == "dono" and acc["telegram"]["linked_ids"] == [111, 222]
        assert acc["alerts"] == {"enabled": True, "daily_summary_hour": 21} and acc["telegram"]["link_code"] is None

        bad = c.patch(f"{API}/account/data", headers=h, json={"phone": "123", "document": "111"})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "invalid_data"
        assert {e["field"] for e in bad.json()["detail"]["errors"]} == {"phone", "document"}
        ok = c.patch(f"{API}/account/data", headers=h, json={"name": "Loja Nova", "phone": "(11) 91234-5678",
                                                             "document": "529.982.247-25"})
        assert ok.status_code == 200
        data = ok.json()["data"]
        assert data["name"] == "Loja Nova" and data["phone"] == "(11) 91234-5678" and data["document"] == "***.982.***-25"

        alerts = c.put(f"{API}/account/alerts", headers=h, json={"alerts_enabled": False, "daily_summary_hour": 8})
        assert alerts.json()["alerts"] == {"enabled": False, "daily_summary_hour": 8}
        assert c.put(f"{API}/account/alerts", headers=h,
                     json={"alerts_enabled": True, "daily_summary_hour": 30}).json()["detail"]["code"] == "invalid"

        code = c.post(f"{API}/account/telegram/code", headers=h).json()["telegram"]["link_code"]
        assert len(code["code"]) == 6 and code["command"] == f"/vincular {code['code']}"
        assert c.delete(f"{API}/account/telegram/999", headers=h).status_code == 404
        assert c.delete(f"{API}/account/telegram/111", headers=h).json()["telegram"]["linked_ids"] == [222]

        # a outra conta não vê o Telegram nem os dados da conta 1
        other = c.get(f"{API}/account", headers=_h(c, "maria")).json()
        assert other["telegram"]["linked_ids"] == [] and other["data"]["name"] == "Loja da Maria"
    with session_scope() as s:
        assert s.get(Account, maria).name == "Loja da Maria"


# --------------------------------------------------------------------------- #
# Acessos da conta
# --------------------------------------------------------------------------- #
def test_admins_create_toggle_and_isolation(owner, maria):
    with client() as c:
        h = _h(c)
        listed = c.get(f"{API}/admins", headers=h).json()
        assert [a["username"] for a in listed["items"]] == ["dono"] and listed["items"][0]["is_me"] is True
        assert [r["key"] for r in listed["roles"]] == ["operator", "superuser"]

        assert c.post(f"{API}/admins", headers=h, json={"username": "a b", "password": "SenhaForte123"}) \
            .json()["detail"]["code"] == "invalid_username"
        assert c.post(f"{API}/admins", headers=h, json={"username": "novo", "password": "123"}) \
            .json()["detail"]["code"] == "weak_password"
        new = c.post(f"{API}/admins", headers=h, json={"username": "Novo", "email": "Novo@Loja.com",
                                                        "password": "SenhaForte123"})
        assert new.status_code == 201, new.text
        new = new.json()
        assert new["username"] == "novo" and new["email"] == "novo@loja.com" and new["role"] == "operator"
        dup = c.post(f"{API}/admins", headers=h, json={"username": "maria", "password": "SenhaForte123"})
        assert dup.status_code == 409 and dup.json()["detail"]["code"] == "already_exists"

        assert c.patch(f"{API}/admins/{new['id']}", headers=h, json={"is_active": False}).json()["is_active"] is False
        assert login(c, "novo").status_code == 401
        me = listed["items"][0]["id"]
        assert c.patch(f"{API}/admins/{me}", headers=h, json={"is_active": False}).json()["detail"]["code"] \
            == "cannot_change_self"

        # Maria não vê nem altera os acessos da conta 1, e quem ela cria fica na conta dela
        hm = _h(c, "maria")
        assert [a["username"] for a in c.get(f"{API}/admins", headers=hm).json()["items"]] == ["maria"]
        assert c.patch(f"{API}/admins/{new['id']}", headers=hm, json={"is_active": True}).status_code == 404
        assert c.patch(f"{API}/admins/{me}", headers=hm, json={"is_active": False}).status_code == 404
        hers = c.post(f"{API}/admins", headers=hm, json={"username": "ajudante", "password": "SenhaForte123"}).json()
    with session_scope() as s:
        opts = {ALL_ACCOUNTS: True}
        assert s.get(AdminUser, hers["id"], execution_options=opts).account_id == maria
        assert s.get(AdminUser, new["id"], execution_options=opts).is_active is False
        assert s.get(AdminUser, me, execution_options=opts).is_active is True
    log = _logs("admin_created")[0]
    assert log.details["via"] == "app" and log.account_id == 1


def test_requires_app_token(owner):
    with client() as c:
        for path in ("/stores", "/stats", "/history", "/account", "/admins"):
            r = c.get(API + path)
            assert r.status_code == 401 and r.json()["detail"]["code"] == "unauthorized", path
