"""Loja ALIEXPRESS no módulo de ofertas. ATENÇÃO: usa respostas SIMULADAS (transporte falso); nomes de campos e
gateway vieram de documentação de terceiros e não foram confirmados com uma conta real."""
from __future__ import annotations

import re
from decimal import Decimal
from urllib.parse import parse_qsl

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from core import settings_service
from database import session_scope
from models import AppSetting, OfferBot, PromoOffer
from offers import aliexpress, collector, posting, resilience
from offers.aliexpress import AliExpressAuthError, AliExpressClient, AliExpressError
from tests.fakes import make_bot

KEY, SECRET, TRACK = "123456", "segredo-ali", "meu_tracking"


def _item(pid, title, price, original=None, discount=None, link=True):
    item = {"product_id": pid, "product_title": title, "target_sale_price": price,
            "product_detail_url": f"https://pt.aliexpress.com/item/{pid}.html",
            "product_main_image_url": f"https://ae01.alicdn.com/kf/{pid}.jpg", "second_level_category_id": "200003"}
    if original:
        item["target_original_price"] = original
    if discount:
        item["discount"] = discount
    if link:
        item["promotion_link"] = f"https://s.click.aliexpress.com/e/_{pid}?tracking={TRACK}"
    return item


ITEMS = [
    _item("1005001", "Fone Bluetooth TWS", "59.90", original="119.80"),
    _item("1005002", "Capinha para fone", "9.90", discount="50%"),
    _item("1005003", "Relógio sem desconto", "120.00"),
]


def _ok(items):
    return {"aliexpress_affiliate_product_query_response": {"resp_result": {
        "resp_code": 200, "resp_msg": "OK", "result": {"products": {"product": items}}}}}


class FakeAli:
    """Simula o gateway: confere a assinatura e devolve produtos ou erros."""

    def __init__(self, items=ITEMS, secret=SECRET):
        self.items, self.secret = items, secret
        self.calls: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        params = dict(parse_qsl(request.content.decode()))
        self.calls.append(params)
        if params.get("app_key") != KEY:
            return httpx.Response(200, json={"error_response": {"code": "29", "sub_code": "InvalidAppKey",
                                                                "msg": "Invalid app Key"}})
        if params.get("sign") != aliexpress.sign(params, self.secret):
            return httpx.Response(200, json={"error_response": {"code": "25", "sub_code": "InvalidSignature",
                                                                "msg": "Invalid signature"}})
        if params["method"] == "aliexpress.affiliate.link.generate":
            urls = params["source_values"].split(",")
            links = [{"source_value": u, "promotion_link": f"https://s.click.aliexpress.com/e/_gen?u={i}"}
                     for i, u in enumerate(urls)]
            return httpx.Response(200, json={"aliexpress_affiliate_link_generate_response": {"resp_result": {
                "resp_code": 200, "result": {"promotion_links": {"promotion_link": links}}}}})
        return httpx.Response(200, json=_ok(self.items))

    def client(self, secret=SECRET, key=KEY) -> AliExpressClient:
        return AliExpressClient(key, secret, TRACK, transport=httpx.MockTransport(self.handler))

    def factory(self):
        return lambda cfg: AliExpressClient(cfg.aliexpress_key, cfg.aliexpress_secret, cfg.aliexpress_tracking,
                                            transport=httpx.MockTransport(self.handler))


def configure_ali():
    with session_scope() as s:
        settings_service.set_values(s, {"aliexpress_app_key": KEY, "aliexpress_app_secret": SECRET,
                                        "aliexpress_tracking_id": TRACK})


ALI_ONLY = {"src_mercadolivre": "0", "src_aliexpress": "1", "aliexpress_keywords": "fone", "min_discount": "20",
            "blocked_words": "capinha", "active_hours": ""}


@pytest.fixture(autouse=True)
def clean_breaker():
    resilience.breaker.reset()
    yield
    resilience.breaker.reset()


def test_sign_is_sorted_hmac_sha256_uppercase():
    sig = aliexpress.sign({"b": "2", "a": "1", "sign": "ignorado"}, "s")
    import hashlib
    import hmac
    assert sig == hmac.new(b"s", b"a1b2", hashlib.sha256).hexdigest().upper()


def test_client_search_prices_and_signed_request():
    fake = FakeAli()
    products = fake.client().search(keywords="fone", sort="price_asc")
    call = fake.calls[0]
    assert call["method"] == "aliexpress.affiliate.product.query" and call["sign_method"] == "sha256"
    assert call["tracking_id"] == TRACK and call["keywords"] == "fone" and call["sort"] == "SALE_PRICE_ASC"
    assert call["target_currency"] == "BRL" and call["ship_to_country"] == "BR"
    by_id = {p.external_id: p for p in products}
    fone = by_id["1005001"]
    assert fone.platform == "aliexpress" and fone.price == Decimal("59.90") and fone.original_price == Decimal("119.80")
    assert fone.discount_pct == 50 and "tracking=" + TRACK in fone.affiliate_url
    assert by_id["1005002"].original_price == Decimal("19.80")          # pelo "50%" de desconto
    assert by_id["1005003"].original_price is None


def test_missing_promotion_link_uses_link_generate_and_drops_when_absent():
    fake = FakeAli(items=[_item("1005009", "Sem link", "10.00", original="30.00", link=False)])
    products = fake.client().search(keywords="x")
    assert [c["method"] for c in fake.calls] == ["aliexpress.affiliate.product.query",
                                                 "aliexpress.affiliate.link.generate"]
    assert products[0].affiliate_url.startswith("https://s.click.aliexpress.com/e/_gen")


def test_client_credential_errors_and_test_connection():
    with pytest.raises(AliExpressAuthError, match="assinatura inválida"):
        FakeAli().client(secret="errado").search(keywords="x")
    with pytest.raises(AliExpressAuthError, match="App Key inválida"):
        FakeAli().client(key="999").search(keywords="x")
    with pytest.raises(AliExpressAuthError):
        AliExpressClient("", "", "")
    steps = FakeAli().client().test_connection()
    assert all(ok for _, ok, _ in steps) and TRACK in steps[-1][2]
    assert not FakeAli().client(secret="errado").test_connection()[0][1]


def test_api_level_error_and_rate_limit():
    def limit(request):
        return httpx.Response(200, json={"aliexpress_affiliate_product_query_response": {"resp_result": {
            "resp_code": 405, "resp_msg": "Call limit"}}})
    c = AliExpressClient(KEY, SECRET, TRACK, transport=httpx.MockTransport(limit))
    with pytest.raises(AliExpressError, match="405") as exc:
        c.search(keywords="x")
    assert not isinstance(exc.value, AliExpressAuthError)


def test_http_429_is_retried_then_succeeds():
    fake, n = FakeAli(), []

    def handler(request):
        n.append(1)
        return httpx.Response(429) if len(n) == 1 else fake.handler(request)

    transport = resilience.RetryTransport(httpx.MockTransport(handler), "aliexpress", attempts=3,
                                          delays=(0.0, 0.0), sleep=lambda s: None, brk=resilience.breaker)
    client = AliExpressClient(KEY, SECRET, TRACK, transport=transport)    # transporte já embrulhado: usado como veio
    assert client.search(keywords="fone") and len(n) == 2


def test_persistent_429_becomes_a_clear_error():
    transport = httpx.MockTransport(lambda request: httpx.Response(429))
    with pytest.raises(AliExpressError, match="429"):
        AliExpressClient(KEY, SECRET, TRACK, transport=transport).search(keywords="fone")


def test_bot_collects_from_aliexpress_with_affiliate_link():
    configure_ali()
    bot = make_bot(config=ALI_ONLY)
    result = collector.run_cycle(bot, aliexpress_factory=FakeAli().factory())
    assert not result.errors, result.errors
    with session_scope() as s:
        offers = {o.external_id: o for o in s.scalars(select(PromoOffer)).all()}
    assert set(offers) == {"1005001"} and offers["1005001"].platform == "aliexpress"
    job = posting.claim_next_post(bot)
    assert "tracking=" + TRACK in job.link


def test_missing_aliexpress_credentials():
    bot = make_bot(config=ALI_ONLY)
    result = collector.run_cycle(bot, aliexpress_factory=FakeAli().factory())
    assert any("AliExpress" in e for e in result.errors)


@pytest.fixture
def panel(fake_client):
    from admin.auth import hash_password
    from admin.views import offers as views
    from app import app
    from models import AdminUser

    with session_scope() as s:
        s.add(AdminUser(username="admin", password_hash=hash_password("SenhaForte123"), is_superuser=True))
    old = views.aliexpress_client_factory
    views.aliexpress_client_factory = FakeAli().factory()
    with TestClient(app) as c:
        tok = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/admin/login").text).group(1)
        c.post("/admin/login", data={"username": "admin", "password": "SenhaForte123", "csrf_token": tok})
        yield c
    views.aliexpress_client_factory = old


def _tok(c, url):
    return re.search(r'name="csrf_token" value="([^"]+)"', c.get(url).text).group(1)


def test_panel_aliexpress_credentials_and_bot_sources(panel):
    c = panel
    r = c.post("/admin/offers/settings", data={"csrf_token": _tok(c, "/admin/offers/settings"),
                                               "store": "aliexpress", "aliexpress_app_key": KEY,
                                               "aliexpress_app_secret": SECRET, "aliexpress_tracking_id": TRACK})
    assert "Credenciais da AliExpress salvas" in r.text and SECRET not in r.text
    with session_scope() as s:
        row = s.get(AppSetting, (1, "aliexpress_app_secret"))
        assert row.is_secret and SECRET not in row.value
    r = c.post("/admin/offers/settings/test", data={"csrf_token": _tok(c, "/admin/offers/settings"),
                                                    "store": "aliexpress"})
    assert "AliExpress · Autenticação e busca de ofertas" in r.text

    bot = make_bot(telegram=("@canal",))
    url = f"/admin/offers/bots/{bot}"
    assert "O que buscar na AliExpress" in c.get(f"{url}?tab=busca").text
    c.post(f"{url}/search", data={"csrf_token": _tok(c, url), "src_aliexpress": "1", "aliexpress_keywords": "fone",
                                  "aliexpress_sort": "commission", "min_discount": "20"})
    with session_scope() as s:
        from offers import bots as bot_service
        cfg = bot_service.config_for(s, s.get(OfferBot, bot))
    assert cfg.use_aliexpress and not cfg.use_mercadolivre and cfg.aliexpress_sort == "commission"
    assert cfg.aliexpress_keywords == ["fone"] and cfg.aliexpress_ready
    r = c.post(f"{url}/run", data={"csrf_token": _tok(c, url)})
    assert "Busca concluída" in r.text
    page = c.get(f"/admin/offers?bot={bot}&status=all").text
    assert "Fone Bluetooth TWS" in page and "badge-store-aliexpress" in page
