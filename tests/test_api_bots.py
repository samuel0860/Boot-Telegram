"""API do app — configuração completa dos bots de ofertas (api/v1_bots.py): paridade com a página do bot no site,
permissões (só o administrador principal altera) e isolamento entre contas."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from admin.auth import hash_password
from core import tenancy
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import AccessLog, Account, AdminUser, OfferBot, OfferStatus, OfferTarget, PromoOffer, TargetChannel
from offers import bot_fields
from offers import bots as bot_service
from offers import config as offer_config
from tests.fakes import G1, G2, FakeEvolution, make_bot, make_post
from tests.test_offers import TOKEN, _getme

PASSWORD = "SenhaForte123"


def _user(username: str, account_id: int = 1, superuser: bool = True) -> None:
    with session_scope() as s:
        s.add(AdminUser(account_id=account_id, username=username, password_hash=hash_password(PASSWORD),
                        is_superuser=superuser))


@pytest.fixture
def api():
    """Cliente do app logado como dono (conta 1) + WhatsApp e Telegram simulados."""
    from admin.views import offers as views
    from app import app

    _user("dono")
    fake = FakeEvolution(state="missing")
    old = views.wa_client_factory, views.telegram_get_me
    views.wa_client_factory = fake.client
    views.telegram_get_me = lambda token: bot_service.telegram_get_me(token, transport=_getme())
    with TestClient(app) as c:
        c.headers["Authorization"] = "Bearer " + _token(c, "dono")
        yield c, fake
    views.wa_client_factory, views.telegram_get_me = old


def _token(c, username: str) -> str:
    r = c.post("/api/v1/auth/login", json={"username": username, "password": PASSWORD, "device": "teste"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _code(r) -> str:
    return r.json()["detail"]["code"]


def _events(action: str) -> list[dict]:
    with session_scope() as s:
        return [e.details for e in s.scalars(select(AccessLog).where(AccessLog.action == action),
                                             execution_options={ALL_ACCOUNTS: True})]


# --------------------------------------------------------------------------- #
# Opções e detalhe
# --------------------------------------------------------------------------- #
def test_options_have_everything_the_forms_need(api):
    c, _ = api
    o = c.get("/api/v1/bots/options").json()
    assert o["can_edit"] is True and o["plan"]["key"] == "agencia" and o["bots"]["can_create"] is True
    assert [s["key"] for s in o["stores"]] == ["shopee", "mercadolivre", "amazon", "tiktok", "aliexpress"]
    assert o["stores"][0]["account_ready"] is False and "Shopee" in o["stores"][0]["missing_message"]
    assert {"id": "MLB1051", "name": "Celulares e Telefones"} in o["ml_categories"]
    assert {s["value"] for s in o["sorts"]["shopee"]} == {"sales", "commission", "relevance", "price_asc"}
    assert o["fields"]["search"]["int"]["interval_minutes"]["min"] == 10
    assert o["fields"]["whatsapp"]["max_per_day"]["max"] == 60
    assert any(p["token"] == "{link}" for p in o["template"]["placeholders"])
    assert [g["key"] for g in o["copy_groups"]] == ["busca", "post", "whatsapp"]


@pytest.mark.parametrize("spec_name", ["int", "whatsapp"])
def test_field_limits_match_what_the_bot_applies(spec_name):
    """Os mín./máx. anunciados ao app são os mesmos que offers.config.parse aplica."""
    specs = bot_fields.INT_FIELDS if spec_name == "int" else {v["key"]: v for v in bot_fields.WA_FIELDS.values()}
    for key, spec in specs.items():
        for raw, expected in ((spec["min"] - 1, spec["min"]), (spec["max"] + 1, spec["max"])):
            cfg = offer_config.parse({key: str(raw)})
            assert getattr(cfg, key) == expected, key


def test_detail_shows_the_whole_bot_page_and_masks_the_token(api):
    c, _ = api
    bot = make_bot("Ofertas Tech", telegram=("@canal1",), whatsapp=(G1,))
    with session_scope() as s:
        b = s.get(OfferBot, bot)
        bot_service.set_token(s, b, TOKEN, bot_service.telegram_get_me(TOKEN, transport=_getme()))
        bot_service.record_seen_chat(s, bot, -100123456789, "Grupo novo", "supergroup", True)
    d = c.get(f"/api/v1/bots/{bot}").json()
    assert d["name"] == "Ofertas Tech" and d["can_edit"] is True
    assert d["telegram"]["username"] == "OfertasTechBot" and d["telegram"]["token_masked"].endswith(TOKEN[-4:])
    assert TOKEN not in str(d)
    assert [t["target_id"] for t in d["telegram"]["targets"]] == ["@canal1"]
    assert d["telegram"]["seen_chats"][0]["title"] == "Grupo novo"
    assert d["whatsapp"]["groups"][0]["target_id"] == G1["id"] and d["whatsapp"]["connection"] is None
    assert d["whatsapp"]["settings"]["max_per_day"] == 20 and d["whatsapp"]["limits"]["phase"] == "aquecimento"
    assert d["search"]["categories"] == ["MLB1000"] and d["search"]["keywords"] == ["air fryer"]
    assert d["search"]["stores"]["mercadolivre"] is True and d["search"]["min_price"] == "0.00"
    assert d["template"]["is_default"] is True and "<b>" in d["template"]["preview"]["telegram_html"]
    assert [n["key"] for n in d["flow"]["chain"]] == ["gatilho", "lojas", "filtros", "horario", "post"]
    assert {n["key"] for n in d["flow"]["outputs"]} == {"telegram", "whatsapp"}
    assert d["setup"]["steps"][0]["section"] == "telegram" and len(d["checklist"]) == 6
    assert d["status"]["level"] in ("ok", "warn", "off", "setup") and "posted_24h" in d["stats"]
    live = c.get(f"/api/v1/bots/{bot}?whatsapp=1").json()["whatsapp"]["connection"]
    assert live["state"] == "missing" and live["qr_image"] is None


# --------------------------------------------------------------------------- #
# Criar, nome, copiar, excluir, pausar todos
# --------------------------------------------------------------------------- #
def test_create_respects_plan_limit(api):
    c, _ = api
    with session_scope() as s:
        s.get(Account, 1).plan = "gratis"
        s.get(Account, 1).is_platform = False
    r = c.post("/api/v1/bots", json={"name": "Primeiro"})
    assert r.status_code == 201, r.text
    assert r.json()["bot"]["name"] == "Primeiro" and r.json()["bot"]["is_active"] is False
    assert _events("offer_bot_created")[0]["via"] == "app"
    r = c.post("/api/v1/bots", json={"name": "Segundo"})
    assert r.status_code == 403 and _code(r) == "plan_limit"
    assert c.get("/api/v1/bots/options").json()["bots"]["can_create"] is False
    assert _code(c.post("/api/v1/bots", json={"name": "  "})) in ("plan_limit", "invalid_name")


def test_rename_copy_and_delete(api):
    c, fake = api
    a = make_bot("A", config={"min_discount": "40", "template": "*{titulo}* {link}"})
    b = make_bot("B")
    r = c.patch(f"/api/v1/bots/{b}", json={"name": " Novo nome "})
    assert r.json()["bot"]["name"] == "Novo nome"
    assert _code(c.patch(f"/api/v1/bots/{b}", json={"name": " "})) == "invalid_name"

    r = c.post(f"/api/v1/bots/{b}/copy", json={"source_id": a, "groups": ["busca", "post"]})
    assert r.status_code == 200, r.text
    assert r.json()["bot"]["search"]["min_discount"] == 40 and r.json()["bot"]["template"]["is_default"] is False
    assert _code(c.post(f"/api/v1/bots/{b}/copy", json={"source_id": b, "groups": ["busca"]})) == "invalid_copy"
    assert _code(c.post(f"/api/v1/bots/{b}/copy", json={"source_id": a, "groups": ["x"]})) == "invalid_copy"

    r = c.post(f"/api/v1/bots/{b}/delete", json={"confirm_name": "errado"})
    assert r.status_code == 422 and _code(r) == "confirm_name_mismatch"
    fake.state = "open"
    assert c.post(f"/api/v1/bots/{b}/delete", json={"confirm_name": "Novo nome"}).json()["deleted"] is True
    assert c.get(f"/api/v1/bots/{b}").status_code == 404 and fake.state == "close"   # número desconectado


def test_pause_all_and_resume(api):
    c, _ = api
    a, b = make_bot("A"), make_bot("B", active=False)
    assert c.post("/api/v1/bots/pause-all").json()["count"] == 1
    d = c.get(f"/api/v1/bots/{a}").json()
    assert d["is_active"] is False and d["status"]["paused_by_all"] is True
    assert c.post("/api/v1/bots/resume-all").json()["count"] == 1
    assert c.get(f"/api/v1/bots/{a}").json()["is_active"] is True
    assert c.get(f"/api/v1/bots/{b}").json()["is_active"] is False


# --------------------------------------------------------------------------- #
# Busca/filtros e modelo do post
# --------------------------------------------------------------------------- #
def test_search_settings_partial_update_and_validation(api):
    c, _ = api
    bot = make_bot()
    r = c.patch(f"/api/v1/bots/{bot}/search", json={
        "stores": {"shopee": True}, "interval_minutes": 60, "min_price": "19,90", "active_hours": "09:00-22:00",
        "shopee_keywords": ["fone", "air fryer"], "categories": ["mlb1051", "MLB1234"], "skip_fake": False,
        "shopee_sort": "commission", "mode": "manual"})
    assert r.status_code == 200, r.text
    s = r.json()["bot"]["search"]
    assert s["stores"] == {"mercadolivre": True, "shopee": True, "amazon": False, "tiktok": False,
                      "aliexpress": False}
    assert s["interval_minutes"] == 60 and s["min_price"] == "19.90" and s["active_hours"] == "09:00-22:00"
    assert s["shopee_keywords"] == ["fone", "air fryer"] and s["categories"] == ["MLB1051", "MLB1234"]
    assert s["skip_fake"] is False and s["mode"] == "manual" and s["max_posts_per_cycle"] == 2   # não mudou
    assert _events("offer_bot_search_saved")[0]["via"] == "app"

    r = c.patch(f"/api/v1/bots/{bot}/search", json={
        "interval_minutes": 5, "active_hours": "25:00", "shopee_categories": ["abc"], "keywords": [f"k{i}" for i in range(11)], "mode": "x", "skip_fake": "sim", "inventado": 1,
        "stores": {"mercadolivre": False, "shopee": False}})
    assert r.status_code == 422 and _code(r) == "invalid_settings"
    assert set(r.json()["detail"]["errors"]) == {"interval_minutes", "active_hours", "shopee_categories", "keywords",
                                                  "mode", "skip_fake", "inventado", "stores"}
    assert c.get(f"/api/v1/bots/{bot}").json()["search"]["interval_minutes"] == 60   # nada salvo


def test_template_save_preview_and_reset(api):
    c, _ = api
    bot = make_bot()
    p = c.post(f"/api/v1/bots/{bot}/template/preview", json={"template": "*{titulo}*\n{cupom}\n{link}"}).json()
    assert p["errors"] == [] and p["telegram_html"].startswith("<b>Smart TV") and "*Smart TV" in p["whatsapp_text"]
    bad = c.post(f"/api/v1/bots/{bot}/template/preview", json={"template": "{xyz}"}).json()
    assert len(bad["errors"]) == 2
    r = c.patch(f"/api/v1/bots/{bot}/template", json={"template": "{titulo}"})
    assert r.status_code == 422 and _code(r) == "invalid_template"
    r = c.patch(f"/api/v1/bots/{bot}/template", json={"template": "*{titulo}* {link}", "default_headline": "OLHA",
                                                      "footer": "rodapé"})
    t = r.json()["bot"]["template"]
    assert t["template"] == "*{titulo}* {link}" and t["default_headline"] == "OLHA" and t["is_default"] is False
    r = c.patch(f"/api/v1/bots/{bot}/template", json={"reset": True})
    t = r.json()["bot"]["template"]
    assert t["is_default"] is True and t["default_headline"] == "" and t["footer"] == "rodapé"


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def test_telegram_token_and_targets(api):
    c, _ = api
    bot = make_bot(telegram=())
    r = c.put(f"/api/v1/bots/{bot}/telegram/token", json={"token": "abc"})
    assert r.status_code == 422 and _code(r) == "invalid_token"
    r = c.put(f"/api/v1/bots/{bot}/telegram/token", json={"token": TOKEN})
    assert r.json()["bot"]["telegram"]["username"] == "OfertasTechBot" and TOKEN not in r.text
    other = make_bot("Outro")
    r = c.put(f"/api/v1/bots/{other}/telegram/token", json={"token": TOKEN})
    assert r.status_code == 409 and _code(r) == "token_in_use"

    r = c.post(f"/api/v1/bots/{bot}/targets", json={"target_id": "canal sem arroba"})
    assert r.status_code == 422 and _code(r) == "invalid_target"
    r = c.post(f"/api/v1/bots/{bot}/targets", json={"target_id": "@meucanal", "name": "Meu canal"})
    assert r.status_code == 201
    tid = r.json()["target"]["id"]
    assert c.post(f"/api/v1/bots/{bot}/targets/{tid}/toggle").json()["target"]["is_active"] is False
    assert c.post(f"/api/v1/bots/{other}/targets/{tid}/toggle").status_code == 404   # destino de outro bot
    assert c.delete(f"/api/v1/bots/{bot}/targets/{tid}").json()["bot"]["telegram"]["targets"] == []
    r = c.delete(f"/api/v1/bots/{bot}/telegram/token")
    assert r.json()["bot"]["telegram"]["connected"] is False


# --------------------------------------------------------------------------- #
# Testar lojas, buscar agora
# --------------------------------------------------------------------------- #
def test_test_stores_and_run_now(api):
    from admin.views import offers as views
    from tests.fakes import configure_ml, ml_factory

    c, _ = api
    bot = make_bot()
    r = c.post(f"/api/v1/bots/{bot}/test").json()
    assert r["ok"] is False and r["results"][0]["step"].startswith("Mercado Livre")
    configure_ml()
    old = views.ml_client_factory
    views.ml_client_factory = ml_factory()
    try:
        assert c.post(f"/api/v1/bots/{bot}/test").json()["ok"] is True
        run = c.post(f"/api/v1/bots/{bot}/run").json()
    finally:
        views.ml_client_factory = old
    assert run["kind"] == "ok" and run["collected"] > 0 and run["message"].startswith("Busca concluída")
    d = c.get(f"/api/v1/bots/{bot}").json()
    assert d["status"]["last_search"]["by"] == "app:dono"


# --------------------------------------------------------------------------- #
# Ofertas: restaurar e editar
# --------------------------------------------------------------------------- #
def test_offer_restore_and_edit(api):
    c, _ = api
    bot = make_bot()
    offer, _ = make_post(bot, status=OfferStatus.DISCARDED)
    r = c.post(f"/api/v1/bots/{bot}/offers/{offer}/restore")
    assert r.status_code == 200 and r.json()["offer"]["status"] == "new"
    assert _code(c.post(f"/api/v1/bots/{bot}/offers/{offer}/restore")) == "not_restorable"

    r = c.patch(f"/api/v1/bots/{bot}/offers/{offer}", json={"affiliate_url": "http://inseguro"})
    assert r.status_code == 422 and _code(r) == "invalid_affiliate_url"
    r = c.patch(f"/api/v1/bots/{bot}/offers/{offer}", json={"affiliate_url": "https://meli.la/abc",
                                                            "headline": "BAIXOU", "coupon": "DESC10"})
    o = r.json()["offer"]
    assert o["affiliate_url"] == "https://meli.la/abc" and o["coupon"] == "DESC10"
    assert "BAIXOU" in o["caption_telegram"] and "DESC10" in o["caption_whatsapp"]
    o = c.patch(f"/api/v1/bots/{bot}/offers/{offer}", json={"coupon": ""}).json()["offer"]
    assert o["coupon"] is None and o["headline"] == "BAIXOU"      # ausente = não muda; "" = apaga
    assert c.patch(f"/api/v1/bots/{bot}/offers/999999", json={}).status_code == 404


# --------------------------------------------------------------------------- #
# WhatsApp
# --------------------------------------------------------------------------- #
def test_whatsapp_qr_groups_settings_and_test(api):
    c, fake = api
    bot = make_bot(active=False, telegram=())
    r = c.post(f"/api/v1/bots/{bot}/whatsapp/connect")
    assert r.status_code == 200, r.text
    conn = r.json()["connection"]
    assert fake.created == [f"ofertas{bot}"] and conn["state"] == "connecting"
    assert conn["qr_image"] == "data:image/png;base64,AAAA" and conn["waiting_qr"] is True
    poll = c.get(f"/api/v1/bots/{bot}/whatsapp").json()["connection"]
    assert poll["state"] == "connecting" and poll["qr_image"] is None
    assert c.get(f"/api/v1/bots/{bot}/whatsapp?qr=1").json()["connection"]["qr_image"]

    fake.state = "open"
    conn = c.get(f"/api/v1/bots/{bot}/whatsapp").json()["connection"]
    assert conn["connected"] is True and conn["number"] == "+5511999990000"
    assert {g["id"] for g in conn["available_groups"]} == {G1["id"], G2["id"]}

    r = c.post(f"/api/v1/bots/{bot}/whatsapp/toggle")
    assert r.status_code == 409 and _code(r) == "no_groups"
    r = c.put(f"/api/v1/bots/{bot}/whatsapp/groups", json={"group_ids": [G1["id"], "x@s.whatsapp.net",
                                                                         "999999999999@g.us"]})
    assert r.json()["count"] == 1 and r.json()["bot"]["whatsapp"]["groups"][0]["target_id"] == G1["id"]

    r = c.patch(f"/api/v1/bots/{bot}/whatsapp/settings", json={"max_per_window": 50, "window_minutes": 0})
    assert r.status_code == 422 and set(r.json()["detail"]["errors"]) == {"max_per_window", "window_minutes"}
    r = c.patch(f"/api/v1/bots/{bot}/whatsapp/settings", json={"max_per_window": 8, "group_delay_seconds": 20})
    st = r.json()["bot"]["whatsapp"]["settings"]
    assert st["max_per_window"] == 8 and st["group_delay_seconds"] == 20 and st["max_per_day"] == 20

    r = c.post(f"/api/v1/bots/{bot}/whatsapp/toggle")
    assert r.json()["enabled"] is True and "LIGAR" in r.json()["message"]
    assert r.json()["bot"]["whatsapp"]["started_at"] is not None
    assert c.post(f"/api/v1/bots/{bot}/whatsapp/warmup/reset").status_code == 200

    assert _code(c.post(f"/api/v1/bots/{bot}/whatsapp/test", json={"group_id": G2["id"]})) == "invalid_group"
    r = c.post(f"/api/v1/bots/{bot}/whatsapp/test", json={"group_id": G1["id"]})
    assert "enviada" in r.json()["message"] and fake.sent[-1][1] == G1["id"]

    r = c.post(f"/api/v1/bots/{bot}/whatsapp/logout")
    assert r.json()["bot"]["whatsapp"]["enabled"] is False and fake.state == "close"
    assert _events("whatsapp_logout")[0]["via"] == "app"


def test_whatsapp_needs_plan_and_service(api):
    from admin.views import offers as views
    from offers.whatsapp import WhatsAppError

    c, _ = api
    bot = make_bot()
    with session_scope() as s:
        s.get(Account, 1).plan = "gratis"
        s.get(Account, 1).is_platform = False
    r = c.post(f"/api/v1/bots/{bot}/whatsapp/connect")
    assert r.status_code == 403 and _code(r) == "plan_upgrade_required"
    with session_scope() as s:
        s.get(Account, 1).plan = "pro"

    def down():
        raise WhatsAppError("Serviço do WhatsApp indisponível (ConnectError).")
    views.wa_client_factory = down
    r = c.post(f"/api/v1/bots/{bot}/whatsapp/connect")
    assert r.status_code == 503 and _code(r) == "whatsapp_unavailable"
    conn = c.get(f"/api/v1/bots/{bot}/whatsapp").json()["connection"]
    assert conn["state"] == "unknown" and "indisponível" in conn["error"]


# --------------------------------------------------------------------------- #
# Permissões e isolamento
# --------------------------------------------------------------------------- #
def _all_routes(bot: int, target: int, offer: int) -> list[tuple[str, str, dict | None]]:
    return [
        ("get", f"/api/v1/bots/{bot}", None),
        ("patch", f"/api/v1/bots/{bot}", {"name": "x"}),
        ("post", f"/api/v1/bots/{bot}/delete", {"confirm_name": "x"}),
        ("post", f"/api/v1/bots/{bot}/copy", {"source_id": bot, "groups": ["busca"]}),
        ("patch", f"/api/v1/bots/{bot}/search", {"interval_minutes": 60}),
        ("patch", f"/api/v1/bots/{bot}/template", {"footer": "x"}),
        ("post", f"/api/v1/bots/{bot}/template/preview", {}),
        ("put", f"/api/v1/bots/{bot}/telegram/token", {"token": TOKEN}),
        ("delete", f"/api/v1/bots/{bot}/telegram/token", None),
        ("post", f"/api/v1/bots/{bot}/targets", {"target_id": "@outrocanal"}),
        ("post", f"/api/v1/bots/{bot}/targets/{target}/toggle", None),
        ("delete", f"/api/v1/bots/{bot}/targets/{target}", None),
        ("post", f"/api/v1/bots/{bot}/test", None),
        ("post", f"/api/v1/bots/{bot}/run", None),
        ("post", f"/api/v1/bots/{bot}/offers/{offer}/restore", None),
        ("patch", f"/api/v1/bots/{bot}/offers/{offer}", {"coupon": "X"}),
        ("get", f"/api/v1/bots/{bot}/whatsapp", None),
        ("post", f"/api/v1/bots/{bot}/whatsapp/connect", None),
        ("post", f"/api/v1/bots/{bot}/whatsapp/logout", None),
        ("put", f"/api/v1/bots/{bot}/whatsapp/groups", {"group_ids": []}),
        ("patch", f"/api/v1/bots/{bot}/whatsapp/settings", {"max_per_day": 10}),
        ("post", f"/api/v1/bots/{bot}/whatsapp/warmup/reset", None),
        ("post", f"/api/v1/bots/{bot}/whatsapp/toggle", None),
        ("post", f"/api/v1/bots/{bot}/whatsapp/test", {"group_id": G1["id"]}),
    ]


def _call(c, method: str, url: str, body: dict | None):
    if body is None:
        return getattr(c, method)(url)
    return c.request(method.upper(), url, json=body)


def test_other_account_cannot_see_or_change_bots(api):
    c, _ = api
    bot = make_bot("Bot da Conta 1", whatsapp=(G1,), config={"template": "*{titulo}* {link}"})
    offer, _ = make_post(bot, status=OfferStatus.DISCARDED)
    with session_scope() as s:
        target = s.scalar(select(OfferTarget.id).where(OfferTarget.bot_id == bot,
                                                       OfferTarget.channel == TargetChannel.TELEGRAM))
        before = (s.get(OfferBot, bot).name, dict(s.get(OfferBot, bot).config))
        acc = Account(name="Loja da Maria", plan="agencia")
        s.add(acc)
        s.flush()
        other = acc.id
    _user("maria", other)
    with tenancy.use_account(other):
        maria_bot = make_bot("Bot da Maria")
    h = {"Authorization": "Bearer " + _token(c, "maria")}
    c2 = TestClient(c.app)
    c2.headers.update(h)
    for method, url, body in _all_routes(bot, target, offer):
        r = _call(c2, method, url, body)
        assert r.status_code == 404 and _code(r) == "not_found", (method, url, r.status_code, r.text)
    # o bot da Maria não pode copiar do bot da conta 1, nem usar destino/oferta de lá
    r = c2.post(f"/api/v1/bots/{maria_bot}/copy", json={"source_id": bot, "groups": ["busca"]})
    assert r.status_code == 404
    assert c2.post(f"/api/v1/bots/{maria_bot}/targets/{target}/toggle").status_code == 404
    assert c2.post(f"/api/v1/bots/{maria_bot}/offers/{offer}/restore").status_code == 404
    assert c2.get("/api/v1/bots/options").json()["bots"]["count"] == 1
    assert c2.post("/api/v1/bots/pause-all").json()["count"] == 1        # só o bot dela
    with session_scope() as s:
        b = s.get(OfferBot, bot, execution_options={ALL_ACCOUNTS: True})
        assert (b.name, dict(b.config)) == before and b.is_active is True
        assert s.scalar(select(PromoOffer.coupon).where(PromoOffer.id == offer),
                        execution_options={ALL_ACCOUNTS: True}) is None


def test_only_main_admin_changes_bots(api):
    c, _ = api
    bot = make_bot(whatsapp=(G1,))
    offer, _ = make_post(bot, status=OfferStatus.DISCARDED)
    with session_scope() as s:
        target = s.scalar(select(OfferTarget.id).where(OfferTarget.bot_id == bot))
    _user("ajudante", superuser=False)
    c2 = TestClient(c.app)
    c2.headers["Authorization"] = "Bearer " + _token(c, "ajudante")
    open_to_all = {("get", f"/api/v1/bots/{bot}"), ("post", f"/api/v1/bots/{bot}/template/preview"),
                   ("get", f"/api/v1/bots/{bot}/whatsapp"), ("post", f"/api/v1/bots/{bot}/offers/{offer}/restore"),
                   ("patch", f"/api/v1/bots/{bot}/offers/{offer}")}
    for method, url, body in _all_routes(bot, target, offer):
        r = _call(c2, method, url, body)
        if (method, url) in open_to_all:
            assert r.status_code == 200, (method, url, r.text)
        else:
            assert r.status_code == 403 and _code(r) == "forbidden", (method, url, r.status_code)
    for url in ("/api/v1/bots/pause-all", "/api/v1/bots/resume-all"):
        assert _code(c2.post(url)) == "forbidden"
    assert _code(c2.post("/api/v1/bots", json={"name": "x"})) == "forbidden"
    d = c2.get(f"/api/v1/bots/{bot}").json()
    assert d["can_edit"] is False
    assert c2.get(f"/api/v1/bots/{bot}/whatsapp?qr=1").json()["connection"]["qr_image"] is None
    assert c2.get("/api/v1/bots/options").json()["bots"]["can_create"] is False


def test_whatsapp_window_minutes_and_legacy_hours(tmp_path=None):
    from offers import bot_fields
    out, err = bot_fields.parse_whatsapp({"window_minutes": 30})
    assert out == {"wa_window_minutes": "30"} and not err
    out, err = bot_fields.parse_whatsapp({"window_hours": 2})          # app antigo
    assert out == {"wa_window_minutes": "120"} and not err
    assert "window_minutes" in bot_fields.field_specs()["whatsapp"]
    assert "window_hours" in bot_fields.field_specs()["whatsapp"]
