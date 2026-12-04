"""Fluxo visual do bot (aba "Fluxo"): cada etapa vira um bloco, como num editor de automação.

    Gatilho → Lojas → Filtros → Horário → Modelo do post ⇉ Telegram / WhatsApp

Cada bloco diz se está pronto (ok), se falta algo (warn) ou se está desligado (off) e leva para a
configuração daquela etapa. Aqui só se monta o resumo; a edição continua nas abas do bot.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from models import OfferBot, TargetChannel
from offers import bots as bot_service
from offers import post_template, whatsapp
from offers.config import BotConfig


@dataclass
class Node:
    key: str
    title: str
    subtitle: str
    icon: str
    status: str            # ok | warn | off | lock
    href: str
    lines: list[str] = field(default_factory=list)
    hint: str = ""


@dataclass
class Store:
    key: str
    name: str
    short: str
    on: bool
    ready: bool
    label: str = ""


def _money(v) -> str:
    return f"R$ {v:,.0f}".replace(",", ".")


def build(bot: OfferBot, cfg: BotConfig, plan, values: dict) -> dict:
    base = f"/admin/offers/bots/{bot.id}"
    stores = [
        Store("shopee", "Shopee", "S", cfg.use_shopee, cfg.shopee_credentials_ok, "Shopee"),
        Store("mercadolivre", "Mercado Livre", "ML", cfg.use_mercadolivre, cfg.credentials_ok, "M. Livre"),
        Store("amazon", "Amazon", "a", cfg.use_amazon, cfg.amazon_credentials_ok, "Amazon"),
        Store("tiktok", "TikTok Shop", "T", cfg.use_tiktok, cfg.tiktok_credentials_ok, "TikTok"),
        Store("aliexpress", "AliExpress", "Ali", cfg.use_aliexpress, cfg.aliexpress_credentials_ok, "AliExpress"),
    ]
    on = [s for s in stores if s.on]
    missing = [s.name for s in on if not s.ready]

    trigger = Node(
        "gatilho", "Busca automática" if cfg.mode == "auto" else "Aprovação manual",
        f"a cada {cfg.interval_minutes} min", "repeat",
        "ok" if bot.is_active else "off", f"{base}?tab=busca#publicacao",
        [f"até {cfg.max_posts_per_cycle} ofertas por busca",
         "publica sozinho" if cfg.mode == "auto" else "você aprova cada oferta"],
        "Ligue o bot no botão acima" if not bot.is_active else "")
    shop = Node(
        "lojas", "Lojas", ", ".join(s.name for s in on) if on else "nenhuma loja", "cart",
        "warn" if (not on or missing) else "ok", f"{base}?tab=busca#lojas",
        [f"{s.name}: {'pronta' if s.ready else 'falta a conta'}" for s in on] or ["escolha pelo menos uma loja"],
        f"Falta a conta: {', '.join(missing)}" if missing else ("" if on else "Escolha de onde buscar"))
    price = []
    if cfg.min_price and cfg.min_price > 0:
        price.append(f"de {_money(cfg.min_price)}")
    if cfg.max_price and cfg.max_price > 0:
        price.append(f"até {_money(cfg.max_price)}")
    filters = Node(
        "filtros", "Filtros", f"desconto ≥ {cfg.min_discount}%", "sliders", "ok", f"{base}?tab=busca#filtros",
        [" ".join(price) if price else "qualquer preço",
         f"{len(cfg.blocked_words)} palavra(s) bloqueada(s)" if cfg.blocked_words else "sem palavras bloqueadas",
         "detector de desconto falso" if cfg.skip_fake else "sem detector de desconto falso"])
    hours = (f"{cfg.active_start:%H:%M}–{cfg.active_end:%H:%M}" if cfg.active_start and cfg.active_end
             else "24 horas")
    spacing = max(cfg.spacing_seconds // 60, 1)
    schedule = Node(
        "horario", "Horário", hours, "clock", "ok", f"{base}?tab=busca#publicacao",
        [f"1 post a cada {spacing} min" if cfg.spacing_seconds >= 60 else f"1 post a cada {cfg.spacing_seconds} s",
         f"não repete produto por {cfg.no_repeat_days} dias"]
        + ([f"plano {plan.name}: {plan.daily_posts} posts por dia"] if plan.daily_posts else []))
    custom = (cfg.template or "").strip() and cfg.template.strip() != post_template.DEFAULT_TEMPLATE.strip()
    post = Node(
        "post", "Modelo do post", "personalizado" if custom else "modelo padrão", "edit", "ok", f"{base}?tab=post",
        ["foto, preço, desconto e link", f"rodapé: {cfg.footer[:24]}…" if cfg.footer else "sem rodapé"])

    tg = bot_service.active_targets(bot, TargetChannel.TELEGRAM)
    telegram = Node(
        "telegram", "Telegram", f"{len(tg)} canal(is)" if tg else "sem canal", "send",
        "ok" if bot.telegram_token and tg else "warn", f"{base}?tab=telegram",
        [("@" + bot.telegram_username) if bot.telegram_username else "falta o token do @BotFather"]
        + [t.name for t in tg[:3]],
        "" if bot.telegram_token and tg else ("Cadastre o token" if not bot.telegram_token else "Adicione um canal"))
    wa_groups = bot_service.active_targets(bot, TargetChannel.WHATSAPP)
    wa = whatsapp.wa_config(bot, cfg)
    if not plan.whatsapp:
        wa_node = Node("whatsapp", "WhatsApp", "disponível no Pro", "phone", "lock", "/admin/billing",
                       ["grupos do WhatsApp", "assine para liberar"], "Assine o Pro")
    else:
        wa_node = Node(
            "whatsapp", "WhatsApp", f"{len(wa_groups)} grupo(s)" if wa_groups else "não conectado", "phone",
            "ok" if wa.ready else ("off" if not cfg.wa_enabled else "warn"), f"{base}?tab=whatsapp",
            [g.name for g in wa_groups[:3]] or ["conecte um número"],
            "" if wa.ready else ("Opcional" if not cfg.wa_enabled else "Conecte o número"))

    chain = [trigger, shop, filters, schedule, post]
    outputs = [telegram, wa_node]
    ready = all(n.status in ("ok", "off") for n in chain[1:]) and telegram.status == "ok"
    return {"chain": chain, "outputs": outputs, "stores": stores, "running": bot.is_active and ready,
            "ready": ready, "problems": [n for n in chain + outputs if n.status == "warn"]}
