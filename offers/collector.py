"""Coleta de ofertas (Mercado Livre, Shopee e Amazon), POR BOT de ofertas.

Cada bot busca com os próprios filtros (categorias, palavras-chave, desconto...).
O produto fica em promo_offers (compartilhado) e o que o bot faz com ele fica em
offer_posts (um registro por bot):

  run_cycle(bot_id) -> coleta + filtros + grava
                       modo "auto": as melhores vão para a fila (status queued)
                       modo "manual": ficam como "new" esperando aprovação no painel
"""
from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select, true
from sqlalchemy.orm import Session

from core import tenancy
from core.audit import log_event, utcnow
from database import session_scope
from models import OfferBot, OfferPost, OfferStatus, PromoOffer, TargetChannel, WaStatus
from offers import bots as bot_service
from offers import diversity, price_history, resilience
from offers.aliexpress import AliExpressAuthError, AliExpressClient, AliExpressError
from offers.amazon import AmazonAuthError, AmazonClient, AmazonError
from offers.config import BotConfig
from offers.mercadolivre import MercadoLivreClient, MLAuthError, MLError, MLProduct, Product
from offers.shopee import ShopeeAuthError, ShopeeClient, ShopeeError
from offers.tiktok import TikTokAuthError, TikTokClient, TikTokError

logger = logging.getLogger(__name__)

PLATFORM = "mercadolivre"
DEFAULT_CATEGORIES = ["MLB1051", "MLB1648", "MLB1000", "MLB5726", "MLB1574", "MLB1276"]
MAX_LOOKUPS_PER_CYCLE = 60
EMPTY_RETRY_MINUTES = 15      # busca que não mandou nada para a fila não espera o intervalo inteiro

ClientFactory = Callable[[BotConfig], MercadoLivreClient]
ShopeeFactory = Callable[[BotConfig], ShopeeClient]
AmazonFactory = Callable[[BotConfig], AmazonClient]


def default_client_factory(cfg: BotConfig) -> MercadoLivreClient:
    return MercadoLivreClient(cfg.app_id, cfg.secret_key)


def default_shopee_factory(cfg: BotConfig) -> ShopeeClient:
    return ShopeeClient(cfg.shopee_app_id, cfg.shopee_secret)


def default_amazon_factory(cfg: BotConfig) -> AmazonClient:
    return AmazonClient(cfg.amazon_id, cfg.amazon_secret, cfg.amazon_tag, cfg.amazon_version)


def default_tiktok_factory(cfg: BotConfig) -> TikTokClient:
    """Cliente do TikTok Shop com o token da conta (renovado antes de vencer)."""
    return TikTokClient(cfg.tiktok_app_key, cfg.tiktok_app_secret, bot_service.tiktok_token())


TikTokFactory = Callable[[BotConfig], TikTokClient]


def default_aliexpress_factory(cfg: BotConfig) -> AliExpressClient:
    return AliExpressClient(cfg.aliexpress_key, cfg.aliexpress_secret, cfg.aliexpress_tracking)


AliExpressFactory = Callable[[BotConfig], AliExpressClient]


# --------------------------------------------------------------------------- #
# Ordem de publicação
# --------------------------------------------------------------------------- #
def offer_score(offer: PromoOffer) -> float:
    """Pontuação (opção "pontuação" do bot): quanto maior, antes sai.

    1 ponto por % de desconto + 2 pontos por % de comissão + até 10 pontos pela nota
    (acima de 4,0) + vendas em escala logarítmica (10 vendidos ≈ 5 pts, 1.000 ≈ 15 pts).
    """
    score = float(offer.discount_pct or 0)
    score += 2 * float(offer.commission_rate or 0) * 100
    if offer.rating:
        score += max(-10.0, min(10.0, (float(offer.rating) - 4.0) * 10))
    if offer.sold:
        score += 5 * math.log10(1 + offer.sold)
    return round(score, 2)


def needs_affiliate_link(offer: PromoOffer) -> bool:
    """Mercado Livre sem link de afiliado (meli.la) não paga comissão: não sai sozinho."""
    return offer.platform == PLATFORM and not offer.affiliate_url


@dataclass
class CycleResult:
    collected: int = 0
    eligible: int = 0
    new: int = 0
    updated: int = 0
    queued: int = 0
    suspicious: int = 0
    no_affiliate: int = 0
    similar: int = 0          # deixadas de fora por serem parecidas com outra (produtos diversos)
    same_price: int = 0       # já publicadas antes e sem queda de preço suficiente para repetir
    errors: list[str] = field(default_factory=list)
    stores_down: list[str] = field(default_factory=list)   # lojas com o disjuntor aberto (puladas neste ciclo)
    finished_at: str = ""

    def summary(self) -> str:
        s = (f"{self.collected} produtos lidos, {self.eligible} dentro dos filtros, "
             f"{self.new} novos, {self.queued} enviados para a fila")
        if self.suspicious:
            s += f", {self.suspicious} com desconto suspeito (não publicadas)"
        if self.no_affiliate:
            s += f", {self.no_affiliate} do Mercado Livre aguardando o seu link de afiliado"
        if self.similar:
            s += f", {self.similar} parecida(s) com outras (puladas para variar)"
        if self.same_price:
            s += f", {self.same_price} já publicada(s) sem queda de preço (não repetidas)"
        if self.errors:
            s += f" — {len(self.errors)} aviso(s): " + "; ".join(self.errors[:3])
        return s


# --------------------------------------------------------------------------- #
# Coleta e filtros
# --------------------------------------------------------------------------- #
def collect(client: MercadoLivreClient, cfg: BotConfig, result: CycleResult) -> list[MLProduct]:
    sources: list[tuple[str, list[tuple[str, str]]]] = []
    categories = cfg.categories or ([] if cfg.keywords else DEFAULT_CATEGORIES)
    for cat in categories:
        try:
            sources.append((f"mais-vendidos:{cat}", client.highlights(cat)))
        except MLAuthError:
            raise
        except MLError as exc:
            result.errors.append(f"categoria {cat}: {exc}")
    for kw in cfg.keywords:
        try:
            sources.append((f"busca:{kw}"[:100], [(pid, "PRODUCT") for pid in client.search_products(kw)]))
        except MLAuthError:
            raise
        except MLError as exc:
            result.errors.append(f"busca '{kw}': {exc}")

    products: dict[str, MLProduct] = {}
    lookups = 0
    queues = [list(ids) for _, ids in sources]   # intercala as fontes
    names = [name for name, _ in sources]
    while lookups < MAX_LOOKUPS_PER_CYCLE and any(queues):
        for idx, queue in enumerate(queues):
            if not queue or lookups >= MAX_LOOKUPS_PER_CYCLE:
                continue
            ext_id, kind = queue.pop(0)
            if ext_id in products:
                continue
            lookups += 1
            try:
                if kind == "PRODUCT":
                    p = client.product(ext_id, source=names[idx])
                elif kind == "ITEM":
                    p = client.item(ext_id, source=names[idx])
                else:
                    p = None
            except MLAuthError:
                raise
            except MLError as exc:
                result.errors.append(f"{ext_id}: {exc}")
                continue
            if p:
                products[p.external_id] = p
    result.collected += len(products)
    return list(products.values())


def check_filters(p: MLProduct, cfg: BotConfig) -> str | None:
    """Retorna o motivo da recusa, ou None se a oferta passou."""
    discount = p.discount_pct or 0
    if discount < cfg.min_discount:
        return f"desconto {discount}% < {cfg.min_discount}%"
    if cfg.min_price and p.price < cfg.min_price:
        return "preço abaixo do mínimo"
    if cfg.max_price and p.price > cfg.max_price:
        return "preço acima do máximo"
    title = p.title.lower()
    for word in cfg.blocked_words:
        if word in title:
            return f"palavra bloqueada: {word}"
    return None


def upsert_offer(session: Session, p: MLProduct, now: datetime) -> tuple[PromoOffer, bool]:
    platform = getattr(p, "platform", PLATFORM) or PLATFORM
    offer = session.scalar(
        select(PromoOffer).where(PromoOffer.platform == platform, PromoOffer.external_id == p.external_id)
        .with_for_update()
    )
    created = offer is None
    if created:
        offer = PromoOffer(platform=platform, external_id=p.external_id)
        session.add(offer)
    if p.affiliate_url and not offer.affiliate_url:
        offer.affiliate_url = p.affiliate_url  # Shopee/Amazon: a API já devolve o link de afiliado da sua conta
    offer.title = p.title
    offer.product_url = p.url
    offer.image_url = p.image
    offer.price = p.price
    offer.original_price = p.original_price
    offer.discount_pct = p.discount_pct
    offer.free_shipping = p.free_shipping
    offer.category_id = p.category_id
    offer.source = p.source
    offer.last_seen_at = now
    offer.commission_rate = getattr(p, "commission_rate", None)
    offer.rating = getattr(p, "rating", None)
    offer.sold = getattr(p, "sold", None)
    session.flush()
    price_history.update(session, offer, now)
    return offer, created


def post_for(session: Session, offer_id: int, bot_id: int) -> tuple[OfferPost, bool]:
    """Registro da oferta neste bot (cria se não existir). Retorna (post, criado?)."""
    stmt = select(OfferPost).where(OfferPost.offer_id == offer_id, OfferPost.bot_id == bot_id).with_for_update()
    post = session.scalar(stmt)
    if post is not None:
        return post, False
    post = OfferPost(offer_id=offer_id, bot_id=bot_id, status=OfferStatus.NEW, wa_status=WaStatus.NONE)
    session.add(post)
    session.flush()
    return post, True


def repost_is_worth_it(session: Session, post: OfferPost, offer: PromoOffer, cfg: BotConfig) -> bool:
    """Passado o prazo, o produto só volta se o preço caiu de verdade desde o último post (cfg.repost_min_drop %).

    Sem histórico de preço não dá para comparar: deixa voltar (como sempre foi).
    """
    if cfg.repost_min_drop <= 0:
        return True
    before = price_history.price_at(session, offer.id, post.posted_at)
    if before is None or before <= 0:
        return True
    return offer.price <= before * (1 - Decimal(cfg.repost_min_drop) / 100)


def recent_titles(session: Session, bot_id: int, now: datetime, cfg: BotConfig) -> list[str]:
    """Nomes do que este bot já publicou ou deixou na fila nas últimas `diverse_hours` horas."""
    since = now - timedelta(hours=cfg.diverse_hours)
    return list(session.scalars(
        select(PromoOffer.title).join(OfferPost, OfferPost.offer_id == PromoOffer.id)
        .where(OfferPost.bot_id == bot_id, OfferPost.status.in_((OfferStatus.QUEUED, OfferStatus.POSTED)),
               func.coalesce(OfferPost.posted_at, OfferPost.queued_at) >= since)
    ).all())


def _save(bot_id: int, products: list[MLProduct], cfg: BotConfig, result: CycleResult, *, allow_queue: bool) -> None:
    from offers import whatsapp

    now = utcnow()
    with session_scope() as session:
        seen_posts = []
        for p in products:
            if check_filters(p, cfg):
                continue
            result.eligible += 1
            offer, _ = upsert_offer(session, p, now)
            if cfg.skip_fake and offer.price_note:
                result.suspicious += 1
            post, created = post_for(session, offer.id, bot_id)
            if created:
                result.new += 1
            else:
                result.updated += 1
            repost_after = now - timedelta(days=cfg.no_repeat_days)
            if post.status == OfferStatus.POSTED and post.posted_at and post.posted_at < repost_after:
                if repost_is_worth_it(session, post, offer, cfg):
                    post.status = OfferStatus.NEW  # já pode ser repostada
                else:
                    result.same_price += 1
            elif post.status == OfferStatus.FAILED:
                post.status = OfferStatus.NEW
            seen_posts.append(post.id)

        session.flush()   # a sessão não grava sozinha: sem isso, o produto liberado para repostar só entraria na fila na busca seguinte
        if allow_queue and cfg.mode == "auto" and seen_posts:
            candidates = session.scalars(
                select(OfferPost).join(PromoOffer, PromoOffer.id == OfferPost.offer_id)
                .where(OfferPost.id.in_(seen_posts), OfferPost.status == OfferStatus.NEW,
                       PromoOffer.price_note.is_(None) if cfg.skip_fake else true())
            ).all()
            ready = []
            for post in candidates:
                if cfg.ml_require_affiliate and needs_affiliate_link(post.offer):
                    result.no_affiliate += 1
                else:
                    ready.append(post)
            if cfg.rank_by == "score":
                ready.sort(key=lambda p: (offer_score(p.offer), -float(p.offer.price)), reverse=True)
            else:
                ready.sort(key=lambda p: (p.offer.discount_pct or 0, -float(p.offer.price)), reverse=True)
            if cfg.diverse:
                best, result.similar = diversity.pick(
                    ready, cfg.max_posts_per_cycle, title_of=lambda p: p.offer.title,
                    group_of=lambda p: p.offer.source or p.offer.platform,
                    recent_titles=recent_titles(session, bot_id, now, cfg))
            else:
                best = ready[:cfg.max_posts_per_cycle]
            bot = session.get(OfferBot, bot_id)
            for post in best:
                post.status = OfferStatus.QUEUED
                post.queued_at = now
                whatsapp.mark_pending(post, bot, cfg)
            result.queued = len(best)


SHOPEE_PAGES = 5      # a busca da Shopee percorre as páginas 1 a 5, uma por ciclo


def shopee_page(interval_minutes: int, now: float | None = None) -> int:
    """Página da Shopee deste ciclo (1 a 5). Sempre a página 1 devolvia os mesmos produtos a cada ciclo e, depois
    de publicados, a busca ficava em "0 novos"; girando as páginas, cada ciclo olha um trecho diferente da lista."""
    slot = int((time.time() if now is None else now) // 60 // max(int(interval_minutes), 1))
    return slot % SHOPEE_PAGES + 1


def collect_shopee(client: ShopeeClient, cfg: BotConfig, result: CycleResult) -> list[Product]:
    """Ofertas da Shopee por palavra-chave e/ou categoria (ou as mais vendidas, se nada for informado)."""
    page = shopee_page(cfg.interval_minutes)
    products: dict[str, Product] = {}
    searches: list[tuple[str, dict]] = [(f"shopee:{kw}"[:100], {"keyword": kw}) for kw in cfg.shopee_keywords]
    searches += [(f"shopee:cat {c}", {"category_id": c}) for c in cfg.shopee_categories]
    if not searches:
        searches = [("shopee:mais vendidos", {})]
    for i, (name, kwargs) in enumerate(searches):
        if i:
            time.sleep(0.5)   # não bate na API da Shopee em rajada (ajuda a evitar o erro 10000)
        try:
            for p in client.offers(sort=cfg.shopee_sort, limit=20, page=page, source=name, **kwargs):
                products.setdefault(p.external_id, p)
        except ShopeeAuthError:
            raise
        except ShopeeError as exc:
            result.errors.append(f"{name}: {exc}")
    return list(products.values())


def collect_amazon(client: AmazonClient, cfg: BotConfig, result: CycleResult) -> list[Product]:
    """Ofertas da Amazon por palavra-chave e/ou categoria (browse node).

    A busca já pede à Amazon só produtos com o desconto mínimo do bot.
    """
    products: dict[str, Product] = {}
    searches: list[tuple[str, dict]] = [(f"amazon:{kw}"[:100], {"keywords": kw}) for kw in cfg.amazon_keywords]
    searches += [(f"amazon:cat {n}", {"browse_node_id": n}) for n in cfg.amazon_nodes]
    if not searches:
        searches = [("amazon:ofertas", {"keywords": "oferta"})]
    for name, kwargs in searches:
        try:
            for p in client.search(sort=cfg.amazon_sort, min_saving=cfg.min_discount, source=name, **kwargs):
                products.setdefault(p.external_id, p)
        except AmazonAuthError:
            raise
        except AmazonError as exc:
            result.errors.append(f"{name}: {exc}")
    return list(products.values())


def collect_tiktok(client: TikTokClient, cfg: BotConfig, result: CycleResult) -> list[Product]:
    """Produtos com comissão do TikTok Shop, já com o SEU link de afiliado."""
    products: dict[str, Product] = {}
    searches = [(f"tiktok:{kw}"[:100], [kw]) for kw in cfg.tiktok_keywords] or [("tiktok:mais comissão", None)]
    for name, keywords in searches:
        try:
            for p in client.search_with_links(keywords, sort=cfg.tiktok_sort, min_commission=cfg.tiktok_min_commission,
                                              source=name):
                products.setdefault(p.external_id, p)
        except TikTokAuthError:
            raise
        except TikTokError as exc:
            result.errors.append(f"{name}: {exc}")
    return list(products.values())


def collect_aliexpress(client: AliExpressClient, cfg: BotConfig, result: CycleResult) -> list[Product]:
    """Ofertas da AliExpress por palavra-chave; o link já vem com o SEU Tracking ID."""
    products: dict[str, Product] = {}
    searches = [(f"aliexpress:{kw}"[:100], kw) for kw in cfg.aliexpress_keywords] or [("aliexpress:ofertas", "oferta")]
    for name, keywords in searches:
        try:
            for p in client.search(keywords=keywords, sort=cfg.aliexpress_sort, source=name):
                products.setdefault(p.external_id, p)
        except AliExpressAuthError:
            raise
        except AliExpressError as exc:
            result.errors.append(f"{name}: {exc}")
    return list(products.values())


MISSING_MSG = {
    "Mercado Livre": "Configure o App ID e a Secret Key do Mercado Livre em Ofertas → Lojas e APIs.",
    "Shopee": "Configure o AppID e a Senha da Shopee em Ofertas → Lojas e APIs.",
    "Amazon": "Configure o Credential ID, o Secret e o Partner Tag da Amazon em Ofertas → Lojas e APIs.",
    "AliExpress": "Configure a App Key, o App Secret e o Tracking ID da AliExpress em Ofertas → Lojas e APIs.",
    "TikTok Shop": "Cadastre o app do TikTok Shop e conecte a sua conta de criador em Ofertas → Lojas e APIs.",
}


def run_cycle(bot_id: int, client_factory: ClientFactory = default_client_factory, *,
              shopee_factory: ShopeeFactory = default_shopee_factory,
              amazon_factory: AmazonFactory = default_amazon_factory,
              tiktok_factory: TikTokFactory | None = None, aliexpress_factory: AliExpressFactory | None = None,
              triggered_by: str = "bot") -> CycleResult:
    """Executa um ciclo completo do bot (todas as lojas ligadas nele).

    Nunca lança exceção: erros vão em result.errors.
    """
    with session_scope() as session:
        bot = session.get(OfferBot, bot_id)
        account_id = bot.account_id if bot is not None else None
    if account_id is None:
        result = CycleResult()
        result.errors.append("bot não encontrado")
        return result
    with tenancy.use_account(account_id):     # tudo o que o ciclo gravar pertence à conta do bot
        return _run_cycle(bot_id, client_factory, shopee_factory=shopee_factory, amazon_factory=amazon_factory,
                          tiktok_factory=tiktok_factory or default_tiktok_factory,
                          aliexpress_factory=aliexpress_factory or default_aliexpress_factory,
                          triggered_by=triggered_by)


def _run_cycle(bot_id: int, client_factory: ClientFactory, *, shopee_factory: ShopeeFactory,
               amazon_factory: AmazonFactory, tiktok_factory: TikTokFactory,
               aliexpress_factory: AliExpressFactory, triggered_by: str) -> CycleResult:
    result = CycleResult()
    with session_scope() as session:
        bot = session.get(OfferBot, bot_id)
        cfg = bot_service.config_for(session, bot)
    for store in cfg.missing_credentials():
        result.errors.append(MISSING_MSG[store])
    if not cfg.any_store:
        result.errors.append("Nenhuma loja ligada neste bot (aba Busca e filtros).")

    products: list[Product] = []

    def run_store(key: str, label: str, ready: bool, factory, collector_fn, error_type: type[Exception]) -> None:
        """Busca numa loja. Loja fora do ar (disjuntor aberto) é pulada e as outras seguem."""
        if not ready:
            return
        if resilience.breaker.is_open(key):
            result.errors.append(resilience.down_message(key))
            result.stores_down.append(key)
            return
        try:
            with factory(cfg) as client:
                found = collector_fn(client, cfg, result)
            if key != "mercadolivre":          # o do Mercado Livre já soma o `collected` por dentro
                result.collected += len(found)
            products.extend(found)
        except error_type as exc:
            result.errors.append(f"{label}: {exc}" if key == "mercadolivre" else str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Erro na busca de %s do bot %s", label, bot_id)
            result.errors.append(f"{label}: erro inesperado {exc.__class__.__name__}")
        if resilience.breaker.is_open(key) and key not in result.stores_down:
            result.stores_down.append(key)      # caiu durante este ciclo
            result.errors.append(resilience.down_message(key))

    run_store("mercadolivre", "Mercado Livre", cfg.ml_ready, client_factory, collect, MLError)
    run_store("shopee", "Shopee", cfg.shopee_ready, shopee_factory, collect_shopee, ShopeeError)
    run_store("amazon", "Amazon", cfg.amazon_ready, amazon_factory, collect_amazon, AmazonError)
    run_store("tiktok", "TikTok Shop", cfg.tiktok_ready, tiktok_factory, collect_tiktok, TikTokError)
    run_store("aliexpress", "AliExpress", cfg.aliexpress_ready, aliexpress_factory, collect_aliexpress,
              AliExpressError)
    if products:
        try:
            # só manda para a fila automaticamente se o bot estiver ligado
            _save(bot_id, products, cfg, result, allow_queue=cfg.enabled)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Erro ao gravar ofertas do bot %s", bot_id)
            result.errors.append(f"erro inesperado: {exc.__class__.__name__}")

    result.finished_at = utcnow().isoformat()
    with session_scope() as session:
        bot_service.update_state(session, bot_id, last_run_at=result.finished_at, last_result={
            "summary": result.summary(), "by": triggered_by, "ok": not result.errors or result.eligible > 0,
            "queued": result.queued, "stores_down": result.stores_down})
        log_event(session, "offers_cycle", bot_id=bot_id, collected=result.collected, eligible=result.eligible,
                  new=result.new, queued=result.queued, errors=result.errors[:5] or None, by=triggered_by,
                  stores_down=result.stores_down or None)
    logger.info("Ciclo de ofertas do bot %s (%s): %s", bot_id, triggered_by, result.summary())
    return result


def is_cycle_due(bot: OfferBot, cfg: BotConfig, now: datetime | None = None) -> bool:
    has_destination = any(t.is_active for t in bot.targets)
    if not (cfg.enabled and cfg.sources_ready and has_destination):
        return False
    now = now or utcnow()
    if not cfg.active_now(now):
        return False
    last = bot_service.last_run(bot)
    if last is None:
        return True
    wait = cfg.interval_minutes
    previous = last_result(bot)
    if previous.get("ok") and previous.get("queued") == 0 and cfg.mode == "auto":
        wait = min(wait, EMPTY_RETRY_MINUTES)   # a busca não achou nada para postar: tenta de novo mais cedo
    return now - last >= timedelta(minutes=wait)


def last_result(bot: OfferBot) -> dict:
    data = (bot.state or {}).get("last_result") or {}
    if isinstance(data, str):
        try:
            return json.loads(data)
        except ValueError:
            return {}
    return data


# --------------------------------------------------------------------------- #
# Ações do painel / do modo conversor
# --------------------------------------------------------------------------- #
def set_offer_details(session: Session, offer: PromoOffer, affiliate_url: str | None, headline: str | None,
                      coupon: str | None) -> None:
    """None = não altera; "" = limpa. Link de afiliado, chamada e cupom são da oferta (mesma conta)."""
    if affiliate_url is not None:
        offer.affiliate_url = affiliate_url or None
    if headline is not None:
        offer.headline = headline.strip()[:120] or None
    if coupon is not None:
        offer.coupon = coupon.strip()[:40] or None


def queue_post(offer_id: int, bot_id: int, *, telegram: bool = True, whatsapp_too: bool = True,
               admin_id: int | None = None, ip: str | None = None, first: bool = False) -> bool:
    """Coloca a oferta na fila do bot (Telegram e/ou WhatsApp). first=True: fura a fila do Telegram
    (post manual sai antes das ofertas automáticas que já estavam esperando)."""
    from offers import whatsapp

    with session_scope() as session:
        bot = session.get(OfferBot, bot_id)
        if bot is None or session.get(PromoOffer, offer_id) is None:
            return False
        cfg = bot_service.config_for(session, bot)
        post, _ = post_for(session, offer_id, bot_id)
        changed = False
        if telegram and post.status != OfferStatus.QUEUED and bot_service.active_targets(bot, TargetChannel.TELEGRAM):
            post.status = OfferStatus.QUEUED
            post.queued_at = utcnow() - timedelta(days=1) if first else utcnow()
            post.error = None
            changed = True
        if whatsapp_too:
            if post.wa_status not in (WaStatus.PENDING,):
                post.wa_status = WaStatus.NONE
            changed = whatsapp.mark_pending(post, bot, cfg) or changed
        if changed:
            log_event(session, "offer_queued", admin_user_id=admin_id, ip_address=ip, offer_id=offer_id, bot_id=bot_id)
        return changed


def discard_post(offer_id: int, bot_id: int, admin_id: int | None = None, ip: str | None = None) -> bool:
    with session_scope() as session:
        post, _ = post_for(session, offer_id, bot_id)
        if post.status == OfferStatus.DISCARDED:
            return False
        post.status = OfferStatus.DISCARDED
        if post.wa_status == WaStatus.PENDING:
            post.wa_status = WaStatus.SKIPPED
            post.wa_error = "descartada"
        log_event(session, "offer_discarded", admin_user_id=admin_id, ip_address=ip, offer_id=offer_id, bot_id=bot_id)
        return True


def restore_post(offer_id: int, bot_id: int) -> None:
    with session_scope() as session:
        post, _ = post_for(session, offer_id, bot_id)
        if post.status in (OfferStatus.DISCARDED, OfferStatus.FAILED):
            post.status = OfferStatus.NEW


def stats(bot_id: int) -> dict:
    with session_scope() as session:
        rows = session.execute(select(OfferPost.status, func.count()).where(OfferPost.bot_id == bot_id)
                               .group_by(OfferPost.status)).all()
        counts = {s.value: 0 for s in OfferStatus}
        counts.update({status.value: n for status, n in rows})
        since = utcnow() - timedelta(hours=24)
        counts["posted_24h"] = session.scalar(
            select(func.count()).select_from(OfferPost).where(
                OfferPost.bot_id == bot_id, OfferPost.posted_at >= since, OfferPost.status == OfferStatus.POSTED))
        counts["wa_24h"] = session.scalar(
            select(func.count()).select_from(OfferPost).where(OfferPost.bot_id == bot_id, OfferPost.wa_sent_at >= since))
        counts["last_posted_at"] = session.scalar(
            select(func.max(OfferPost.posted_at)).where(OfferPost.bot_id == bot_id,
                                                        OfferPost.status == OfferStatus.POSTED))
        counts["wa_pending"] = session.scalar(
            select(func.count()).select_from(OfferPost).where(OfferPost.bot_id == bot_id,
                                                              OfferPost.wa_status == WaStatus.PENDING))
        return counts
