"""PRODUTOS DIVERSOS, repostagem só com queda de preço e nova tentativa mais rápida quando nada foi para a fila."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from core.audit import utcnow
from database import session_scope
from models import OfferBot, OfferPost, OfferStatus, PriceHistory, PromoOffer
from offers import bots as bot_service
from offers import collector, diversity
from offers.mercadolivre import MLProduct
from tests.fakes import configure_ml, make_bot


def prod(ext, title, price="80.00", original="160.00", source="busca:fone"):
    return MLProduct(external_id=ext, title=title, url=f"https://ml/{ext}", image=None, price=Decimal(price),
                     original_price=Decimal(original), category_id="MLB1", source=source)


def run_save(bot_id, products):
    with session_scope() as s:
        cfg = bot_service.config_for(s, s.get(OfferBot, bot_id))
    result = collector.CycleResult()
    collector._save(bot_id, products, cfg, result, allow_queue=True)
    return result


def statuses(bot_id):
    with session_scope() as s:
        rows = s.execute(select(PromoOffer.external_id, OfferPost.status).join(OfferPost, OfferPost.offer_id == PromoOffer.id)
                         .where(OfferPost.bot_id == bot_id)).all()
        return dict(rows)


# --------------------------------------------------------------------------- #
# Parecidos
# --------------------------------------------------------------------------- #
def test_similar_titles_ignore_color_size_and_accents():
    a = diversity.tokens("Fone de Ouvido Bluetooth TWS Sem Fio Preto")
    b = diversity.tokens("Fones Bluetooth TWS Sem Fio Branco com Case")
    assert diversity.similar(a, b)
    assert diversity.tokens("Relógio Inteligente Smartwatch Y68 Rosa") == diversity.tokens("Relogio Inteligente SMARTWATCH y68 preto")


def test_different_products_are_not_similar():
    fone = diversity.tokens("Fone Bluetooth TWS Sem Fio Preto")
    fryer = diversity.tokens("Fritadeira Air Fryer 4L Mondial")
    assert not diversity.similar(fone, fryer)
    # modelos diferentes do mesmo tipo de produto continuam sendo produtos diferentes
    assert not diversity.similar(diversity.tokens("Samsung Galaxy A15 128GB"), diversity.tokens("Samsung Galaxy S24 256GB"))
    assert not diversity.similar(frozenset(), fone)


def test_pick_spreads_sources_and_never_takes_similar():
    items = [("Fone Bluetooth TWS Preto", "a"), ("Fone Bluetooth TWS Branco", "a"), ("Fritadeira Air Fryer 4L", "a"),
             ("Cadeira Gamer Ergonômica", "b"), ("Mochila Notebook Impermeável", "b")]
    chosen, skipped = diversity.pick(items, 3, title_of=lambda x: x[0], group_of=lambda x: x[1])
    # 1ª passada: um de cada origem (fone da "a", cadeira da "b"); depois completa sem repetir o fone parecido
    assert [c[0] for c in chosen] == ["Fone Bluetooth TWS Preto", "Fritadeira Air Fryer 4L", "Cadeira Gamer Ergonômica"]
    assert skipped == 1


def test_pick_avoids_what_was_posted_recently():
    items = [("Fone Bluetooth TWS Preto", "a"), ("Mochila Notebook Impermeável", "a")]
    chosen, skipped = diversity.pick(items, 2, title_of=lambda x: x[0], group_of=lambda x: x[1],
                                     recent_titles=["Fone TWS Bluetooth Branco"])
    assert [c[0] for c in chosen] == ["Mochila Notebook Impermeável"] and skipped == 1


# --------------------------------------------------------------------------- #
# Na busca
# --------------------------------------------------------------------------- #
FONES = [prod("MLB1", "Fone Bluetooth TWS Sem Fio Preto", "60.00", "200.00"),
         prod("MLB2", "Fone TWS Bluetooth Sem Fio Branco com Case", "65.00", "190.00"),
         prod("MLB3", "Fones de Ouvido Bluetooth TWS Sem Fio Azul", "70.00", "180.00"),
         prod("MLB4", "Fritadeira Air Fryer 4L Mondial", "250.00", "400.00", source="busca:air fryer")]


def test_cycle_queues_diverse_products_only():
    configure_ml()
    bot = make_bot(config={"max_posts_per_cycle": "3"})
    result = run_save(bot, FONES)
    st = statuses(bot)
    assert st["MLB1"] == OfferStatus.QUEUED and st["MLB4"] == OfferStatus.QUEUED
    assert st["MLB2"] == OfferStatus.NEW and st["MLB3"] == OfferStatus.NEW
    assert result.queued == 2 and result.similar == 2
    assert "parecida" in result.summary()


def test_cycle_skips_what_is_similar_to_recent_posts():
    configure_ml()
    bot = make_bot(config={"max_posts_per_cycle": "3"})
    run_save(bot, FONES)
    again = run_save(bot, [prod("MLB9", "Fone Bluetooth TWS Sem Fio Rosa", "50.00", "200.00")])
    assert again.queued == 0 and again.similar == 1
    assert statuses(bot)["MLB9"] == OfferStatus.NEW


def test_turning_diversity_off_keeps_the_old_behavior():
    configure_ml()
    bot = make_bot(config={"max_posts_per_cycle": "3", "diverse": "0"})
    result = run_save(bot, FONES)
    assert result.queued == 3 and result.similar == 0
    assert [k for k, v in statuses(bot).items() if v == OfferStatus.QUEUED] == ["MLB1", "MLB2", "MLB3"]


# --------------------------------------------------------------------------- #
# Repetir produto só com preço melhor
# --------------------------------------------------------------------------- #
def _posted_before(bot_id, price="100.00", days=10):
    """Produto já publicado há `days` dias, quando custava `price`."""
    when = utcnow() - timedelta(days=days)
    with session_scope() as s:
        offer = PromoOffer(platform="mercadolivre", external_id="MLB50", title="Air Fryer 5L Philco",
                           product_url="https://ml/MLB50", price=Decimal(price), original_price=Decimal("300.00"),
                           discount_pct=60, last_seen_at=when)
        s.add(offer)
        s.flush()
        s.add(PriceHistory(offer_id=offer.id, price=Decimal(price), seen_at=when - timedelta(hours=1)))
        s.add(OfferPost(offer_id=offer.id, bot_id=bot_id, status=OfferStatus.POSTED, posted_at=when, queued_at=when))


def test_old_post_returns_only_with_a_real_price_drop():
    configure_ml()
    bot = make_bot()
    _posted_before(bot)
    same = run_save(bot, [prod("MLB50", "Air Fryer 5L Philco", "98.00", "300.00")])      # só 2% mais barato
    assert statuses(bot)["MLB50"] == OfferStatus.POSTED and same.same_price == 1 and same.queued == 0
    better = run_save(bot, [prod("MLB50", "Air Fryer 5L Philco", "85.00", "300.00")])    # 15% mais barato
    assert statuses(bot)["MLB50"] == OfferStatus.QUEUED and better.queued == 1


def test_repost_without_price_rule_comes_back_like_before():
    configure_ml()
    bot = make_bot(config={"repost_min_drop": "0"})
    _posted_before(bot)
    assert run_save(bot, [prod("MLB50", "Air Fryer 5L Philco", "100.00", "300.00")]).queued == 1


# --------------------------------------------------------------------------- #
# Tentar de novo mais cedo
# --------------------------------------------------------------------------- #
def _due(last_ago_min, last_result):
    configure_ml()
    bot = make_bot(state={"last_run_at": (utcnow() - timedelta(minutes=last_ago_min)).isoformat(),
                          "last_result": last_result})
    with session_scope() as s:
        b = s.get(OfferBot, bot)
        _ = list(b.targets)
        cfg = bot_service.config_for(s, b)
    return collector.is_cycle_due(b, cfg)


def test_search_that_queued_nothing_retries_in_15_minutes():
    assert _due(20, {"ok": True, "queued": 0})          # intervalo é 45 min, mas a última busca não achou nada
    assert not _due(10, {"ok": True, "queued": 0})      # ainda é cedo
    assert not _due(20, {"ok": True, "queued": 2})      # a última mandou posts: espera o intervalo normal
    assert not _due(20, {"ok": False, "queued": 0})     # deu erro: não martela as lojas


# --------------------------------------------------------------------------- #
# Opções no painel e na API do app
# --------------------------------------------------------------------------- #
def test_new_options_are_saved_and_validated():
    from offers import bot_fields, config

    values, errors = bot_fields.parse_search({"diverse": False, "diverse_hours": 24, "repost_min_drop": 0}, config.merged({}))
    assert not errors and values == {"diverse": "0", "diverse_hours": "24", "repost_min_drop": "0"}
    cfg = config.parse(values)
    assert cfg.diverse is False and cfg.diverse_hours == 24 and cfg.repost_min_drop == 0
    _, bad = bot_fields.parse_search({"diverse_hours": 0, "repost_min_drop": 95, "diverse": "sim"}, config.merged({}))
    assert set(bad) == {"diverse_hours", "repost_min_drop", "diverse"}
    cfg_default = config.parse({})
    assert cfg_default.diverse and cfg_default.diverse_hours == 72 and cfg_default.repost_min_drop == 10
