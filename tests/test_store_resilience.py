"""Nova tentativa e disjuntor por loja: erro temporário não derruba o ciclo, uma loja fora do ar não para as outras."""
from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from database import session_scope
from models import OfferBot, PromoOffer
from offers import alerts, collector, resilience
from offers.shopee import ShopeeClient
from tests.fakes import configure_ml, make_bot, ml_factory
from tests.test_offers_shopee import APP_ID, SECRET, SHOPEE_ONLY, FakeShopee, configure_shopee


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def clean_breaker():
    resilience.breaker.reset()
    yield
    resilience.breaker.reset()


def retry(inner, store="shopee", *, brk=None, attempts=3, sleeps=None):
    sleeps = [] if sleeps is None else sleeps
    return resilience.RetryTransport(httpx.MockTransport(inner), store, attempts=attempts, delays=(1.0, 3.0),
                                     sleep=sleeps.append, brk=brk or resilience.breaker)


def get(transport):
    with httpx.Client(transport=transport) as c:
        return c.get("https://loja.test/x")


# --------------------------------------------------------------------------- #
# Nova tentativa
# --------------------------------------------------------------------------- #
def test_transient_failures_are_retried_with_backoff_then_succeed():
    calls, sleeps = [], []

    def handler(request):
        calls.append(1)
        return httpx.Response(503) if len(calls) < 3 else httpx.Response(200, json={"ok": True})

    r = get(retry(handler, sleeps=sleeps))
    assert r.status_code == 200 and len(calls) == 3
    assert len(sleeps) == 2 and 1.0 <= sleeps[0] <= 1.3 and 3.0 <= sleeps[1] <= 3.7   # espera crescente


def test_network_errors_and_timeouts_are_retried():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectTimeout("lento", request=request)
        if len(calls) == 2:
            raise httpx.ConnectError("caiu", request=request)
        return httpx.Response(200)

    assert get(retry(handler)).status_code == 200 and len(calls) == 3


def test_429_honors_retry_after_and_does_not_count_for_breaker():
    sleeps, calls = [], []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": "4"})

    r = get(retry(handler, sleeps=sleeps))
    assert r.status_code == 429 and len(calls) == 3                 # devolve o 429 para o cliente tratar
    assert all(4.0 <= s <= 4.9 for s in sleeps)
    assert not resilience.breaker.is_open("shopee") and resilience.breaker._failures == {}


def test_client_errors_are_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401)

    assert get(retry(handler)).status_code == 401 and len(calls) == 1


# --------------------------------------------------------------------------- #
# Disjuntor
# --------------------------------------------------------------------------- #
def test_breaker_opens_after_consecutive_failures_and_probes_after_cooldown():
    clock = Clock()
    brk = resilience.Breaker(threshold=3, cooldown=300, clock=clock)
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(500)

    t = retry(handler, brk=brk, attempts=1)
    for _ in range(3):
        assert get(t).status_code == 500
    assert brk.is_open("shopee") and not brk.is_open("amazon")      # só a loja que falhou
    n = len(calls)
    with pytest.raises(httpx.ConnectError, match="disjuntor"):
        get(t)
    assert len(calls) == n                                          # a chamada nem saiu
    clock.now += 301                                                # passou o tempo: uma prova
    assert get(t).status_code == 500 and brk.is_open("shopee")      # falhou: abre de novo
    clock.now += 301
    t2 = retry(lambda r: httpx.Response(200), brk=brk, attempts=1)
    assert get(t2).status_code == 200 and not brk.is_open("shopee") # passou: fecha


def test_success_resets_failure_streak():
    brk = resilience.Breaker(threshold=3, cooldown=300, clock=Clock())
    bad = retry(lambda r: httpx.Response(502), brk=brk, attempts=1)
    good = retry(lambda r: httpx.Response(200), brk=brk, attempts=1)
    get(bad), get(bad), get(good), get(bad), get(bad)
    assert not brk.is_open("shopee")                                # falhas não foram seguidas


def test_wrap_keeps_test_transports_and_wraps_real_network():
    mock = httpx.MockTransport(lambda r: httpx.Response(200))
    assert resilience.wrap(mock, "shopee") is mock
    assert isinstance(resilience.wrap(None, "shopee"), resilience.RetryTransport)


# --------------------------------------------------------------------------- #
# Ciclo do bot: uma loja fora do ar, as outras seguem
# --------------------------------------------------------------------------- #
def broken_shopee_factory(sleeps=None):
    def factory(cfg):
        inner = httpx.MockTransport(lambda r: httpx.Response(503, json={}))
        return ShopeeClient(APP_ID, SECRET, transport=resilience.RetryTransport(
            inner, "shopee", attempts=2, delays=(0.0,), sleep=lambda s: None))
    return factory


def test_cycle_continues_with_other_stores_when_one_is_down():
    configure_ml()
    configure_shopee()
    bot = make_bot(config={**SHOPEE_ONLY, "src_mercadolivre": "1", "categories": "MLB1000", "keywords": "",
                           "shopee_keywords": "a, b, c, d, e, f"})
    first = collector.run_cycle(bot, ml_factory(), shopee_factory=broken_shopee_factory())
    with session_scope() as s:
        platforms = set(s.scalars(select(PromoOffer.platform)).all())
    assert platforms == {"mercadolivre"}                             # Mercado Livre foi normal
    assert first.stores_down == ["shopee"] and resilience.breaker.is_open("shopee")
    assert any("Shopee está fora do ar" in e for e in first.errors)

    # próximo ciclo: a Shopee é pulada sem tentar a rede, o Mercado Livre segue
    calls = []
    second = collector.run_cycle(bot, ml_factory(), shopee_factory=lambda cfg: calls.append(1) or FakeShopee().client())
    assert calls == [] and second.stores_down == ["shopee"]
    assert any("Shopee está fora do ar" in e for e in second.errors)


def test_result_and_alert_name_the_store_that_is_down():
    configure_shopee()
    bot_id = make_bot(config=SHOPEE_ONLY)
    for _ in range(resilience.breaker.threshold):
        resilience.breaker.failure("shopee")
    collector.run_cycle(bot_id, shopee_factory=lambda cfg: FakeShopee().client())
    with session_scope() as s:
        bot = s.get(OfferBot, bot_id)
        assert collector.last_result(bot)["stores_down"] == ["shopee"]
        problems = alerts.detect_problems(bot, None, True)
    assert any(key == "store_down_shopee" and "Shopee" in msg for key, msg in problems)
