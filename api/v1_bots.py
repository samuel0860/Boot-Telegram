"""API v1 do app — bots de ofertas: tudo o que a página do bot faz no painel (/admin/offers/bots...).

Contrato em docs/API.md ("Bots — configuração completa"). Mesmas regras de api/v1.py: conta isolada
por core/tenancy (bot de outra conta = 404), erros {"detail": {"message", "code"}}, auditoria com via="app".
O que no site é só do administrador principal continua só dele (403 forbidden).
Os clientes das lojas, do Telegram e do WhatsApp vêm de admin.views.offers (os mesmos do site; os testes trocam lá).
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from admin.common import current_plan, valid_affiliate
from admin.views import offers as views
from api.deps import ApiUser, api_superuser, api_user, client_ip
from api.v1 import _admin, _bot, _offer_out, err, iso
from core import alert_service, settings_service
from core.audit import log_event, utcnow
from database import get_db
from models import OfferBot, OfferPost, OfferStatus, OfferTarget, PromoOffer, TargetChannel
from offers import bot_fields, collector, flow, manual_run, overview, post_template, whatsapp
from offers import bots as bot_service
from offers import config as offer_config
from offers.posting import telegram_caption, whatsapp_caption
from offers.whatsapp import WhatsAppError

router = APIRouter(prefix="/api/v1", tags=["app"])

SETTINGS_PATH = "/admin/offers/settings"
POLL_SECONDS = 3            # o app consulta a situação do WhatsApp a cada 3 s enquanto mostra o QR
QR_REFRESH_SECONDS = 20     # e pede um QR novo a cada 20 s (o do WhatsApp expira)
WA_STATES = {"open": "Conectado", "connecting": "Aguardando a leitura do QR Code", "close": "Desconectado",
             "missing": "Número ainda não conectado", "unknown": "Serviço do WhatsApp indisponível"}
SECTIONS = {"gatilho": "search", "lojas": "stores", "filtros": "filters", "horario": "schedule", "post": "template",
            "telegram": "telegram", "whatsapp": "whatsapp"}
TAB_SECTIONS = {"telegram": "telegram", "busca": "stores", "whatsapp": "whatsapp", "post": "template"}


def _invalid(message: str, code: str, errors: dict[str, str] | None = None) -> HTTPException:
    detail: dict[str, Any] = {"message": message, "code": code}
    if errors:
        detail["errors"] = errors
    return HTTPException(422, detail=detail)


def _log(db: Session, request: Request, user: ApiUser, action: str, **details) -> None:
    log_event(db, action, admin_user_id=user.admin_id, ip_address=client_ip(request), via="app", **details)


def _section(href: str) -> str:
    tab = href.split("tab=", 1)[1].split("#", 1)[0] if "tab=" in href else ""
    return TAB_SECTIONS.get(tab, "general")


def _target_out(t: OfferTarget) -> dict:
    return {"id": t.id, "channel": t.channel.value, "target_id": t.target_id, "name": t.name,
            "is_active": t.is_active, "created_at": iso(t.created_at)}


def _previews(cfg: offer_config.BotConfig, template: str | None = None, headline: str | None = None,
              footer: str | None = None) -> dict:
    tpl = cfg.template if template is None else (template or post_template.DEFAULT_TEMPLATE)
    args = (views.SAMPLE_POST, tpl, cfg.default_headline if headline is None else headline.strip(),
            cfg.footer if footer is None else footer.strip())
    return {"telegram_html": post_template.render_telegram(*args), "whatsapp_text": post_template.render_whatsapp(*args)}


# --------------------------------------------------------------------------- #
# WhatsApp: situação ao vivo (Evolution API)
# --------------------------------------------------------------------------- #
def _wa_connection(bot: OfferBot, user: ApiUser, want_qr: bool) -> dict:
    """Igual à aba WhatsApp do site: estado do número, grupos do número e o QR Code (quando pedido)."""
    state, number, qr, groups, error = "unknown", None, None, [], None
    try:
        with views.wa_client_factory() as client:
            state = client.state(bot.wa_instance)
            if state == "open":
                number = client.owner_number(bot.wa_instance)
                try:
                    groups = client.groups(bot.wa_instance)
                except WhatsAppError as exc:
                    error = f"Não foi possível listar os grupos: {exc}"
            elif want_qr and state in ("connecting", "close") and user.is_superuser:
                qr = client.qr_code(bot.wa_instance)
    except WhatsAppError as exc:
        error = str(exc)
    selected = {t.target_id for t in bot.targets if t.channel == TargetChannel.WHATSAPP and t.is_active}
    return {"state": state, "state_label": WA_STATES.get(state, state), "connected": state == "open",
            "number": f"+{number}" if number else None,
            "available_groups": [{"id": g["id"], "name": g["name"], "size": g.get("size"),
                                  "selected": g["id"] in selected} for g in groups],
            "qr_image": qr, "waiting_qr": want_qr and state != "open", "error": error,
            "poll_seconds": POLL_SECONDS, "qr_refresh_seconds": QR_REFRESH_SECONDS}


def _wa_block(bot: OfferBot, cfg: offer_config.BotConfig, plan, user: ApiUser, *, live: bool = False,
              want_qr: bool = False) -> dict:
    wa = whatsapp.wa_config(bot, cfg)
    st = whatsapp.limits_status(bot.id, wa, cfg)
    p = st["plan"]
    return {
        "available_in_plan": plan.whatsapp, "instance": bot.wa_instance, "enabled": cfg.wa_enabled,
        "ready": wa.ready, "started_at": iso(wa.started_at),
        "groups": [_target_out(t) for t in bot.targets if t.channel == TargetChannel.WHATSAPP],
        "settings": bot_fields.whatsapp_values(cfg),
        "limits": {"phase": p.phase, "warmup_day": p.warmup_day, "daily_cap": p.daily_cap,
                   "window_hours": p.window_hours, "window_minutes": p.window_minutes, "window_cap": p.window_cap,
                   "interval_minutes": p.interval_minutes, "sent_today": st["today"],
                   "sent_in_window": st["in_window"], "pending": st["pending"], "last_sent_at": iso(st["last"]),
                   "next_allowed_at": iso(st["next_allowed"])},
        "connection": _wa_connection(bot, user, want_qr) if live else None,
    }


# --------------------------------------------------------------------------- #
# Detalhe do bot (tudo o que a página do bot mostra)
# --------------------------------------------------------------------------- #
def _node(n) -> dict:
    return {"key": n.key, "title": n.title, "subtitle": n.subtitle, "icon": n.icon, "status": n.status,
            "lines": n.lines, "hint": n.hint, "section": "plans" if n.status == "lock" else SECTIONS[n.key],
            "web_path": n.href}


def _detail(db: Session, bot: OfferBot, user: ApiUser, *, live_whatsapp: bool = False) -> dict:
    cfg = bot_service.config_for(db, bot)
    values = offer_config.merged(bot.config)
    plan = current_plan(db)
    stats = collector.stats(bot.id)
    online = alert_service.bot_online(settings_service.get_all(db), key=alert_service.OFFERS_HEARTBEAT)
    ov = overview.build(bot, cfg, stats, online, utcnow())
    fl = flow.build(bot, cfg, plan, values)
    last = collector.last_result(bot)
    tg = [t for t in bot.targets if t.channel == TargetChannel.TELEGRAM]
    wa_targets = [t for t in bot.targets if t.channel == TargetChannel.WHATSAPP]
    known = {t.target_id for t in tg}
    custom = cfg.template.strip() != post_template.DEFAULT_TEMPLATE.strip()
    token = bot_service.token_of(bot)
    others = db.scalars(select(OfferBot).where(OfferBot.id != bot.id).order_by(OfferBot.id)).all()
    if fl["running"]:
        hint = f"busca a cada {cfg.interval_minutes} min e publica sozinho"
    else:
        hint = "complete os blocos com “!”" if not fl["ready"] else "ligue para começar a publicar"
    checklist = (
        ("store_account", "Loja configurada (Mercado Livre, Shopee, Amazon, TikTok Shop ou AliExpress)", cfg.sources_ready,
         False, "store_accounts"),
        ("telegram_token", "Token do Telegram (bot próprio no @BotFather)", bot.telegram_username, False, "telegram"),
        ("telegram_target", "Canal/grupo do Telegram cadastrado", any(t.is_active for t in tg), False, "telegram"),
        ("whatsapp", "WhatsApp conectado com grupos (opcional)", cfg.wa_enabled and bool(wa_targets), True,
         "whatsapp"),
        ("first_search", "Primeira busca realizada", last.get("summary"), False, "general"),
        ("active", "Bot ligado", bot.is_active, False, "general"),
    )
    stores = (("shopee", "Shopee", cfg.use_shopee, cfg.shopee_credentials_ok),
              ("mercadolivre", "Mercado Livre", cfg.use_mercadolivre, cfg.credentials_ok),
              ("amazon", "Amazon", cfg.use_amazon, cfg.amazon_credentials_ok),
              ("tiktok", "TikTok Shop", cfg.use_tiktok, cfg.tiktok_credentials_ok),
              ("aliexpress", "AliExpress", cfg.use_aliexpress, cfg.aliexpress_credentials_ok))
    return {
        "id": bot.id, "name": bot.name, "is_active": bot.is_active, "created_at": iso(bot.created_at),
        "can_edit": user.is_superuser,
        "status": {
            "level": ov.level, "level_label": ov.level_label, "problems": ov.problems,
            "running": fl["running"], "ready": fl["ready"],
            "label": "Rodando" if fl["running"] else ("Ligado, mas falta configurar" if bot.is_active else "Desligado"),
            "hint": hint,
            "paused_by_all": bool((bot.state or {}).get("paused_by_all")),
            "offers_module_online": online,
            "last_post_at": iso(ov.last_post_at), "next_search_at": iso(ov.next_search_at),
            "last_search": {"summary": last.get("summary") or None, "ok": last.get("ok"), "by": last.get("by"),
                            "at": (bot.state or {}).get("last_run_at")} if last else None,
        },
        "stats": {"posted_24h": stats["posted_24h"], "whatsapp_24h": stats["wa_24h"], "queued": stats["queued"],
                  "waiting": stats["new"], "posted": stats["posted"], "discarded": stats["discarded"],
                  "failed": stats["failed"], "whatsapp_pending": stats["wa_pending"]},
        "setup": {"done": ov.done_steps, "required": ov.required_steps,
                  "steps": [{"key": s.key, "label": s.label, "done": s.done, "optional": s.optional,
                     "section": _section(s.href)}
                            for s in ov.steps]},
        "checklist": [{"key": k, "label": label, "done": bool(done), "optional": opt, "section": sec}
                      for k, label, done, opt, sec in checklist],
        "flow": {"chain": [_node(n) for n in fl["chain"]], "outputs": [_node(n) for n in fl["outputs"]],
                 "stores": [{"key": s.key, "name": s.name, "short": s.short, "label": s.label, "on": s.on,
                             "ready": s.ready} for s in fl["stores"]],
                 "problems": [n.key for n in fl["problems"]]},
        "stores": [{"key": key, "name": name, "enabled": on, "account_ready": ready,
                    "missing_message": None if ready else collector.MISSING_MSG[name]}
                   for key, name, on, ready in stores],
        "search": bot_fields.search_values(cfg, values),
        "template": {"template": cfg.template, "is_default": not custom, "default_headline": cfg.default_headline,
                     "footer": cfg.footer, "preview": _previews(cfg)},
        "telegram": {
            "connected": bool(bot.telegram_token), "username": bot.telegram_username,
            "link": f"https://t.me/{bot.telegram_username}" if bot.telegram_username else None,
            "token_masked": settings_service.mask(token) if token else None,
            "targets": [_target_out(t) for t in tg],
            "seen_chats": [{"id": str(c.get("id")), "title": c.get("title"), "type": c.get("type"),
                            "can_post": bool(c.get("can_post")), "at": c.get("at")}
                           for c in (bot.state or {}).get("seen_chats", []) if str(c.get("id")) not in known],
        },
        "whatsapp": _wa_block(bot, cfg, plan, user, live=live_whatsapp),
        "copy_sources": [{"id": o.id, "name": o.name, "telegram_username": o.telegram_username} for o in others],
    }


def _respond(db: Session, bot_id: int, user: ApiUser, message: str, **extra) -> dict:
    db.expire_all()
    return {"message": message, **extra, "bot": _detail(db, _bot(db, bot_id), user)}


# --------------------------------------------------------------------------- #
# Opções dos formulários
# --------------------------------------------------------------------------- #
@router.get("/bots/options")
def bot_options(user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    plan = current_plan(db)
    count = db.scalar(select(func.count()).select_from(OfferBot)) or 0
    store_cfg = offer_config.parse({}, **bot_service.store_kwargs(settings_service.get_all(db)))
    ready = {"shopee": store_cfg.shopee_credentials_ok, "mercadolivre": store_cfg.credentials_ok,
             "amazon": store_cfg.amazon_credentials_ok, "tiktok": store_cfg.tiktok_credentials_ok,
             "aliexpress": store_cfg.aliexpress_credentials_ok}
    full = count >= plan.max_offer_bots
    return {
        "can_edit": user.is_superuser,
        "plan": {"key": plan.key, "name": plan.name, "max_offer_bots": plan.max_offer_bots, "whatsapp": plan.whatsapp,
                 "daily_posts": plan.daily_posts},
        "bots": {"count": count, "max": plan.max_offer_bots, "can_create": user.is_superuser and not full,
                 "limit_message": f"O plano {plan.name} permite até {plan.max_offer_bots} bot(s) de promoção. "
                                  "Faça upgrade do plano para criar mais." if full else None,
                 "name_max_length": 80},
        "stores": [{"key": key, "name": name, "short": short, "label": label, "account_ready": ready[key],
                    "missing_message": None if ready[key] else collector.MISSING_MSG[name],
                    "settings_web_path": SETTINGS_PATH} for key, name, short, label, _ in bot_fields.STORES],
        "ml_categories": [{"id": k, "name": v} for k, v in offer_config.ML_CATEGORIES.items()],
        "modes": bot_fields.MODES,
        "rank_by": bot_fields.RANK_BY,
        "sorts": {k: bot_fields.choices(v) for k, v in bot_fields.SORTS.items()},
        "fields": bot_fields.field_specs(),
        "template": bot_fields.template_help(),
        "copy_groups": [{"key": k, "label": label, "default": k != "whatsapp"}
                        for k, (label, _) in bot_service.COPY_GROUPS.items()],
        "telegram": {"token_steps": ["No Telegram, abra o @BotFather e envie /newbot.",
                                     "Escolha o nome e o usuário (terminando em bot).",
                                     "Copie o token que ele envia e cole aqui."],
                     "token_example": "123456789:ABC...", "token_max_length": 100,
                     "target_example": "@meucanal", "target_max_length": 64, "target_name_max_length": 120,
                     "target_help": "Adicione o bot como administrador do canal/grupo (com permissão de publicar). "
                                    "Use @nomedocanal ou o ID (-100...). Canal privado: encaminhe um post do canal "
                                    "para o bot (no privado) e ele responde com o ID.",
                     "botfather_url": "https://t.me/BotFather"},
        "whatsapp": {"connect_steps": ["Pegue o celular com o chip deste bot e abra o WhatsApp.",
                                       "⋮ (ou Configurações) → Aparelhos conectados → Conectar um aparelho.",
                                       "Aponte a câmera para este QR Code."],
                     "states": WA_STATES, "poll_seconds": POLL_SECONDS, "qr_refresh_seconds": QR_REFRESH_SECONDS,
                     "max_groups": 20,
                     "help": "Use um chip só para este bot — se um número for bloqueado, os outros bots continuam."},
        "offer_statuses": [{"value": s.value, "label": lbl} for s, lbl in (
            (OfferStatus.NEW, "Aguardando"), (OfferStatus.QUEUED, "Na fila"), (OfferStatus.POSTED, "Publicadas"),
            (OfferStatus.DISCARDED, "Descartadas"), (OfferStatus.FAILED, "Com falha"))],
        "offer_targets": [{"value": "both", "label": "Telegram e WhatsApp"}, {"value": "telegram", "label": "Telegram"},
                          {"value": "whatsapp", "label": "WhatsApp"}],
        "offer_fields": {"headline_max_length": 120, "coupon_max_length": 40, "affiliate_url_max_length": 500},
        "help": {"pause_all": "“Pausar todos” desliga todos os bots de uma vez (ex.: manutenção, feriado). "
                              "“Retomar” religa só os que estavam ligados antes.",
                 "copy": "Útil para criar um bot novo igual a um que já funciona. Token, canais, grupos e o número "
                         "do WhatsApp não são copiados.",
                 "delete": "Excluir o bot apaga todo o histórico de postagens dele. Não dá para desfazer. "
                           "Digite o nome do bot para confirmar.",
                 "run": "Buscar ofertas agora pode levar até 1 minuto.",
                 "how_it_works": "De tempos em tempos o bot busca ofertas nas lojas com os filtros deste bot e "
                                 "publica, no modelo deste bot, nos destinos deste bot."},
    }


# --------------------------------------------------------------------------- #
# Central: criar, pausar todos, retomar
# --------------------------------------------------------------------------- #
class NameIn(BaseModel):
    name: str = Field(max_length=80)


@router.post("/bots", status_code=201)
def bot_create(body: NameIn, request: Request, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    plan = current_plan(db)
    if (db.scalar(select(func.count()).select_from(OfferBot)) or 0) >= plan.max_offer_bots:
        raise err(403, f"O plano {plan.name} permite até {plan.max_offer_bots} bot(s) de promoção. "
                       "Faça upgrade do plano para criar mais.", "plan_limit")
    try:
        bot = bot_service.create_bot(db, body.name)
    except bot_service.BotError as exc:
        raise _invalid(str(exc), "invalid_name", {"name": str(exc)}) from exc
    _log(db, request, user, "offer_bot_created", bot_id=bot.id, name=bot.name)
    db.commit()
    return _respond(db, bot.id, user, f"Bot “{bot.name}” criado. Agora cadastre o token do Telegram e/ou "
                                      "conecte o WhatsApp.")


@router.post("/bots/pause-all")
def bots_pause_all(request: Request, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    bots = db.scalars(select(OfferBot).where(OfferBot.is_active.is_(True)).with_for_update()).all()
    for b in bots:
        b.is_active = False
        b.state = {**(b.state or {}), "paused_by_all": True}
    _log(db, request, user, "offer_bots_paused_all", count=len(bots))
    db.commit()
    return {"count": len(bots), "message": f"{len(bots)} bot(s) pausado(s). Nada será publicado até você retomar."}


@router.post("/bots/resume-all")
def bots_resume_all(request: Request, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    bots = db.scalars(select(OfferBot).options(selectinload(OfferBot.targets)).with_for_update()).all()
    resumed = 0
    for b in bots:
        if not (b.state or {}).get("paused_by_all"):
            continue
        b.state = {k: v for k, v in (b.state or {}).items() if k != "paused_by_all"}
        if any(t.is_active for t in b.targets):
            b.is_active = True
            resumed += 1
    _log(db, request, user, "offer_bots_resumed_all", count=resumed)
    db.commit()
    return {"count": resumed, "message": f"{resumed} bot(s) religado(s)."}


# --------------------------------------------------------------------------- #
# Um bot
# --------------------------------------------------------------------------- #
@router.get("/bots/{bot_id}")
def bot_detail(bot_id: int, whatsapp_live: bool = Query(False, alias="whatsapp"), user: ApiUser = Depends(api_user),
               db: Session = Depends(get_db)):
    """?whatsapp=1 inclui a situação ao vivo do número (consulta o serviço do WhatsApp)."""
    return _detail(db, _bot(db, bot_id), user, live_whatsapp=whatsapp_live)


@router.patch("/bots/{bot_id}")
def bot_general(bot_id: int, body: NameIn, request: Request, user: ApiUser = Depends(api_superuser),
                db: Session = Depends(get_db)):
    bot = _bot(db, bot_id, lock=True)
    if not body.name.strip():
        raise _invalid("O nome não pode ficar vazio.", "invalid_name", {"name": "O nome não pode ficar vazio."})
    bot.name = body.name.strip()[:80]
    _log(db, request, user, "offer_bot_renamed", bot_id=bot.id, name=bot.name)
    db.commit()
    return _respond(db, bot_id, user, "Nome salvo.")


class DeleteIn(BaseModel):
    confirm_name: str = Field("", max_length=80)


@router.post("/bots/{bot_id}/delete")
def bot_delete(bot_id: int, body: DeleteIn, request: Request, user: ApiUser = Depends(api_superuser),
               db: Session = Depends(get_db)):
    bot = _bot(db, bot_id, lock=True)
    if body.confirm_name.strip() != bot.name:
        msg = "Para excluir, digite o nome do bot exatamente como está."
        raise _invalid(msg, "confirm_name_mismatch", {"confirm_name": msg})
    instance, name = bot.wa_instance, bot.name
    db.delete(bot)
    _log(db, request, user, "offer_bot_deleted", bot_id=bot_id, name=name)
    db.commit()
    if instance:  # desconecta o número (se estiver conectado), como o site
        try:
            with views.wa_client_factory() as client:
                if client.state(instance) not in ("missing",):
                    client.logout(instance)
        except WhatsAppError:
            pass
    return {"deleted": True, "message": f"Bot “{name}” excluído."}


class CopyIn(BaseModel):
    source_id: int
    groups: list[str] = Field(default_factory=list, max_length=10)


@router.post("/bots/{bot_id}/copy")
def bot_copy(bot_id: int, body: CopyIn, request: Request, user: ApiUser = Depends(api_superuser),
             db: Session = Depends(get_db)):
    bot = _bot(db, bot_id, lock=True)
    source = _bot(db, body.source_id)
    groups = list(dict.fromkeys(g for g in body.groups if g in bot_service.COPY_GROUPS))
    if source.id == bot.id or not groups or len(groups) != len(set(body.groups)):
        msg = "Escolha outro bot e pelo menos uma parte para copiar."
        raise _invalid(msg, "invalid_copy", {"source_id" if source.id == bot.id else "groups": msg})
    copied = bot_service.copy_config(source, bot, groups)
    _log(db, request, user, "offer_bot_config_copied", bot_id=bot.id, source_id=source.id, parts=copied)
    db.commit()
    return _respond(db, bot_id, user, f"Copiado de “{source.name}”: {', '.join(copied)}.", copied=copied)


# --------------------------------------------------------------------------- #
# Busca e filtros, modelo do post
# --------------------------------------------------------------------------- #
@router.patch("/bots/{bot_id}/search")
def bot_search(bot_id: int, request: Request, body: dict[str, Any] = Body(...),
               user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    """Só os campos enviados mudam. Campos e limites: GET /bots/options → fields.search."""
    bot = _bot(db, bot_id, lock=True)
    values, errors = bot_fields.parse_search(body, offer_config.merged(bot.config))
    if errors:
        raise _invalid("Confira os campos marcados.", "invalid_settings", errors)
    bot_service.update_config(bot, values)
    cats = len(offer_config.split_list(offer_config.merged(bot.config)["categories"]))
    _log(db, request, user, "offer_bot_search_saved", bot_id=bot.id, categories=cats, fields=sorted(values))
    db.commit()
    return _respond(db, bot_id, user, "Busca e filtros salvos. Valem a partir do próximo ciclo (sem reiniciar).")


class TemplateIn(BaseModel):
    template: str | None = Field(None, max_length=1500)
    default_headline: str | None = Field(None, max_length=120)
    footer: str | None = Field(None, max_length=500)
    reset: bool = False


@router.patch("/bots/{bot_id}/template")
def bot_template(bot_id: int, body: TemplateIn, request: Request, user: ApiUser = Depends(api_superuser),
                 db: Session = Depends(get_db)):
    """Campo ausente = mantém. reset=true volta ao modelo padrão e à chamada automática (como no site)."""
    bot = _bot(db, bot_id, lock=True)
    current = offer_config.merged(bot.config)
    if body.reset:
        text = ""
    elif body.template is not None:
        text = body.template.replace("\r\n", "\n").strip()
    else:
        text = current["template"].strip()
    errors = post_template.validate(text) if text else []
    if errors:
        raise _invalid(" ".join(errors), "invalid_template", {"template": " ".join(errors)})
    headline = "" if body.reset else (current["default_headline"] if body.default_headline is None
                                      else body.default_headline.strip())
    footer = current["footer"] if body.footer is None else body.footer.strip()
    bot_service.update_config(bot, {"template": "" if text == post_template.DEFAULT_TEMPLATE else text,
                                    "default_headline": headline, "footer": footer})
    _log(db, request, user, "offer_bot_template_saved", bot_id=bot.id)
    db.commit()
    return _respond(db, bot_id, user, "Modelo do post salvo.")


class PreviewIn(BaseModel):
    template: str | None = Field(None, max_length=1500)
    default_headline: str | None = Field(None, max_length=120)
    footer: str | None = Field(None, max_length=500)


@router.post("/bots/{bot_id}/template/preview")
def bot_template_preview(bot_id: int, body: PreviewIn, user: ApiUser = Depends(api_user),
                         db: Session = Depends(get_db)):
    """Prévia com um produto de exemplo, sem salvar. Campo ausente = o valor salvo no bot."""
    cfg = bot_service.config_for(db, _bot(db, bot_id))
    text = None if body.template is None else body.template.replace("\r\n", "\n").strip()
    return {"errors": post_template.validate(text) if text else [],
            **_previews(cfg, text, body.default_headline, body.footer)}


# --------------------------------------------------------------------------- #
# Telegram: token e destinos
# --------------------------------------------------------------------------- #
class TokenIn(BaseModel):
    token: str = Field(max_length=100)


@router.put("/bots/{bot_id}/telegram/token")
def bot_token(bot_id: int, body: TokenIn, request: Request, user: ApiUser = Depends(api_superuser),
              db: Session = Depends(get_db)):
    bot = _bot(db, bot_id, lock=True)
    token = body.token.strip()
    try:
        me = views.telegram_get_me(token)
    except bot_service.BotError as exc:
        raise _invalid(str(exc), "invalid_token", {"token": str(exc)}) from exc
    try:
        bot_service.set_token(db, bot, token, me)
    except bot_service.BotError as exc:
        raise err(409, str(exc), "token_in_use") from exc
    _log(db, request, user, "offer_bot_token_set", bot_id=bot.id, username=me.username)
    db.commit()
    return _respond(db, bot_id, user, f"Token salvo: o bot é o @{me.username}. Em até 10 segundos ele fica online.")


@router.delete("/bots/{bot_id}/telegram/token")
def bot_token_remove(bot_id: int, request: Request, user: ApiUser = Depends(api_superuser),
                     db: Session = Depends(get_db)):
    bot = _bot(db, bot_id, lock=True)
    bot_service.clear_token(bot)
    _log(db, request, user, "offer_bot_token_removed", bot_id=bot.id)
    db.commit()
    return _respond(db, bot_id, user, "Token removido. O Telegram deste bot foi desligado.")


class TargetIn(BaseModel):
    target_id: str = Field(max_length=64)
    name: str = Field("", max_length=120)


def _target(db: Session, bot_id: int, target_id: int, lock: bool = False) -> OfferTarget:
    if db.get(OfferBot, bot_id) is None:      # sem carregar os destinos do bot (o destino pode ser apagado)
        raise err(404, "Bot não encontrado.", "not_found")
    target = db.get(OfferTarget, target_id, with_for_update=lock)
    if target is None or target.bot_id != bot_id:
        raise err(404, "Destino não encontrado.", "not_found")
    return target


@router.post("/bots/{bot_id}/targets", status_code=201)
def target_add(bot_id: int, body: TargetIn, request: Request, user: ApiUser = Depends(api_superuser),
               db: Session = Depends(get_db)):
    """Canal ou grupo do Telegram (os grupos do WhatsApp são escolhidos em PUT /bots/{id}/whatsapp/groups)."""
    bot = _bot(db, bot_id, lock=True)
    try:
        target = bot_service.add_target(db, bot, TargetChannel.TELEGRAM, body.target_id, body.name)
    except bot_service.BotError as exc:
        raise _invalid(str(exc), "invalid_target", {"target_id": str(exc)}) from exc
    _log(db, request, user, "offer_target_added", bot_id=bot.id, target=target.target_id)
    db.commit()
    return _respond(db, bot_id, user, f"Destino “{target.name}” adicionado.", target=_target_out(target))


@router.post("/bots/{bot_id}/targets/{target_id}/toggle")
def target_toggle(bot_id: int, target_id: int, request: Request, user: ApiUser = Depends(api_superuser),
                  db: Session = Depends(get_db)):
    target = _target(db, bot_id, target_id, lock=True)
    target.is_active = not target.is_active
    _log(db, request, user, "offer_target_toggled", bot_id=bot_id, target=target.target_id, active=target.is_active)
    db.commit()
    return _respond(db, bot_id, user, "Destino ativado." if target.is_active else "Destino pausado.",
                    target=_target_out(target))


@router.delete("/bots/{bot_id}/targets/{target_id}")
def target_remove(bot_id: int, target_id: int, request: Request, user: ApiUser = Depends(api_superuser),
                  db: Session = Depends(get_db)):
    target = _target(db, bot_id, target_id)
    value = target.target_id
    db.delete(target)
    _log(db, request, user, "offer_target_removed", bot_id=bot_id, target=value)
    db.commit()
    return _respond(db, bot_id, user, "Destino removido.")


# --------------------------------------------------------------------------- #
# Testar lojas, buscar agora
# --------------------------------------------------------------------------- #
@router.post("/bots/{bot_id}/test")
def bot_test(bot_id: int, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    """Testa a conexão com as lojas ligadas no bot (mesmo teste do botão “Testar lojas”)."""
    cfg = bot_service.config_for(db, _bot(db, bot_id))
    db.rollback()
    results = views._test_stores(cfg, cfg.use_mercadolivre, cfg.use_shopee, cfg.use_amazon, cfg.use_tiktok,
                                cfg.use_aliexpress)
    return {"ok": all(r["ok"] for r in results), "results": results}


@router.post("/bots/{bot_id}/run")
def bot_run(bot_id: int, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    """Busca ofertas agora (pode levar até 1 minuto). O ciclo fica no histórico como “app:<usuário>”."""
    _bot(db, bot_id)
    username = _admin(db, user).username
    db.rollback()
    result = manual_run.run(bot_id, client_factory=views.ml_client_factory, shopee_factory=views.shopee_client_factory,
                            amazon_factory=views.amazon_client_factory, triggered_by=f"app:{username}")
    if result is None:   # demorou mais que o limite da requisição: continua em segundo plano
        return {"kind": "warn", "message": "A busca está rodando em segundo plano. Veja o resultado em alguns minutos.",
                "summary": "em andamento", "collected": 0, "eligible": 0, "new": 0, "queued": 0, "suspicious": 0,
                "no_affiliate": 0, "errors": [], "running": True}
    kind = "error" if result.errors and not result.eligible else ("warn" if result.errors else "ok")
    return {"kind": kind, "message": "Busca concluída: " + result.summary(), "summary": result.summary(),
            "collected": result.collected, "eligible": result.eligible, "new": result.new, "queued": result.queued,
            "suspicious": result.suspicious, "no_affiliate": result.no_affiliate, "errors": result.errors}


# --------------------------------------------------------------------------- #
# Ofertas: restaurar e editar (chamada, cupom, link de afiliado)
# --------------------------------------------------------------------------- #
def _post(db: Session, bot_id: int, offer_id: int) -> OfferPost:
    _bot(db, bot_id)
    post = db.scalar(select(OfferPost).options(selectinload(OfferPost.offer))
                     .where(OfferPost.bot_id == bot_id, OfferPost.offer_id == offer_id))
    if post is None:
        raise err(404, "Oferta não encontrada.", "not_found")
    return post


def _offer_full(db: Session, bot_id: int, offer_id: int) -> dict:
    db.expire_all()
    post = _post(db, bot_id, offer_id)
    cfg = bot_service.config_for(db, post.bot)
    return {**_offer_out(post), "caption_telegram": telegram_caption(post.offer, cfg),
            "caption_whatsapp": whatsapp_caption(post.offer, cfg),
            "needs_affiliate_link": collector.needs_affiliate_link(post.offer)}


@router.post("/bots/{bot_id}/offers/{offer_id}/restore")
def offer_restore(bot_id: int, offer_id: int, request: Request, user: ApiUser = Depends(api_user),
                  db: Session = Depends(get_db)):
    post = _post(db, bot_id, offer_id)
    if post.status not in (OfferStatus.DISCARDED, OfferStatus.FAILED):
        raise err(409, "Só dá para restaurar oferta descartada ou com falha.", "not_restorable")
    db.rollback()
    collector.restore_post(offer_id, bot_id)
    _log(db, request, user, "offer_restored", offer_id=offer_id, bot_id=bot_id)
    db.commit()
    return {"message": "Oferta de volta em “Aguardando”.", "offer": _offer_full(db, bot_id, offer_id)}


class OfferEditIn(BaseModel):
    affiliate_url: str | None = Field(None, max_length=500)
    headline: str | None = Field(None, max_length=120)
    coupon: str | None = Field(None, max_length=40)


@router.patch("/bots/{bot_id}/offers/{offer_id}")
def offer_save(bot_id: int, offer_id: int, body: OfferEditIn, request: Request, user: ApiUser = Depends(api_user),
               db: Session = Depends(get_db)):
    """Campo ausente (ou null) = não muda; "" = apaga."""
    _post(db, bot_id, offer_id)
    url = None
    if body.affiliate_url is not None:
        url = valid_affiliate(body.affiliate_url)
        if url is None:
            msg = "Link de afiliado inválido (precisa começar com https://)."
            raise _invalid(msg, "invalid_affiliate_url", {"affiliate_url": msg})
    offer = db.get(PromoOffer, offer_id, with_for_update=True)
    collector.set_offer_details(db, offer, url, body.headline, body.coupon)
    _log(db, request, user, "offer_details_saved", offer_id=offer_id, bot_id=bot_id,
         fields=sorted(body.model_dump(exclude_none=True)))
    db.commit()
    return {"message": "Oferta salva.", "offer": _offer_full(db, bot_id, offer_id)}


# --------------------------------------------------------------------------- #
# WhatsApp do bot
# --------------------------------------------------------------------------- #
@router.get("/bots/{bot_id}/whatsapp")
def wa_status(bot_id: int, qr: bool = False, user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    """Situação ao vivo do número. ?qr=1 traz um QR Code novo (só para o administrador principal)."""
    bot = _bot(db, bot_id)
    return _wa_block(bot, bot_service.config_for(db, bot), current_plan(db), user, live=True, want_qr=qr)


@router.post("/bots/{bot_id}/whatsapp/connect")
def wa_connect(bot_id: int, request: Request, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    bot = _bot(db, bot_id)
    plan = current_plan(db)
    if not plan.whatsapp:
        raise err(403, f"O WhatsApp não faz parte do plano {plan.name}. Faça upgrade para usar.",
                  "plan_upgrade_required")
    try:
        with views.wa_client_factory() as client:
            if client.state(bot.wa_instance) == "missing":
                client.create(bot.wa_instance)
    except WhatsAppError as exc:
        raise err(503, str(exc), "whatsapp_unavailable") from exc
    _log(db, request, user, "whatsapp_connect_started", bot_id=bot.id)
    db.commit()
    bot = _bot(db, bot_id)
    return _wa_block(bot, bot_service.config_for(db, bot), plan, user, live=True, want_qr=True)


@router.post("/bots/{bot_id}/whatsapp/logout")
def wa_logout(bot_id: int, request: Request, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    bot = _bot(db, bot_id, lock=True)
    try:
        with views.wa_client_factory() as client:
            client.logout(bot.wa_instance)
    except WhatsAppError as exc:
        raise err(503, str(exc), "whatsapp_unavailable") from exc
    bot_service.update_config(bot, {"wa_enabled": "0"})
    _log(db, request, user, "whatsapp_logout", bot_id=bot.id)
    db.commit()
    return _respond(db, bot_id, user, "Número desconectado e envios pausados.")


class GroupsIn(BaseModel):
    group_ids: list[str] = Field(default_factory=list, max_length=100)


@router.put("/bots/{bot_id}/whatsapp/groups")
def wa_groups(bot_id: int, body: GroupsIn, request: Request, user: ApiUser = Depends(api_superuser),
              db: Session = Depends(get_db)):
    """Substitui os grupos que recebem as ofertas (até 20, só grupos de que o número participa)."""
    bot = _bot(db, bot_id, lock=True)
    ids = [g for g in dict.fromkeys(body.group_ids) if bot_service.WA_GROUP_RE.match(g)][:20]
    try:
        with views.wa_client_factory() as client:
            names = {g["id"]: g["name"] for g in client.groups(bot.wa_instance)}
    except WhatsAppError:
        names = {t.target_id: t.name for t in bot.targets if t.channel == TargetChannel.WHATSAPP}
    count = bot_service.set_whatsapp_groups(db, bot, [{"id": i, "name": names[i]} for i in ids if i in names])
    _log(db, request, user, "whatsapp_groups_saved", bot_id=bot.id, groups=count)
    db.commit()
    return _respond(db, bot_id, user, f"{count} grupo(s) selecionado(s) para receber as ofertas deste bot.",
                    count=count)


@router.patch("/bots/{bot_id}/whatsapp/settings")
def wa_settings(bot_id: int, request: Request, body: dict[str, Any] = Body(...),
                user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    """Ritmo de envio. Só os campos enviados mudam. Limites: GET /bots/options → fields.whatsapp."""
    bot = _bot(db, bot_id, lock=True)
    values, errors = bot_fields.parse_whatsapp(body)
    if errors:
        raise _invalid("Confira os campos marcados.", "invalid_settings", errors)
    bot_service.update_config(bot, values)
    _log(db, request, user, "whatsapp_limits_saved", bot_id=bot.id)
    db.commit()
    return _respond(db, bot_id, user, "Ritmo de envio salvo.")


@router.post("/bots/{bot_id}/whatsapp/warmup/reset")
def wa_warmup_reset(bot_id: int, request: Request, user: ApiUser = Depends(api_superuser),
                    db: Session = Depends(get_db)):
    _bot(db, bot_id)
    bot_service.update_state(db, bot_id, wa_started_at=utcnow().isoformat())
    _log(db, request, user, "whatsapp_warmup_reset", bot_id=bot_id)
    db.commit()
    return _respond(db, bot_id, user, "Aquecimento reiniciado a partir de hoje.")


@router.post("/bots/{bot_id}/whatsapp/toggle")
def wa_toggle(bot_id: int, request: Request, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    bot = _bot(db, bot_id, lock=True)
    cfg = bot_service.config_for(db, bot)
    enable = not cfg.wa_enabled
    if enable and not bot_service.active_targets(bot, TargetChannel.WHATSAPP):
        raise err(409, "Selecione pelo menos um grupo antes de ativar os envios.", "no_groups")
    bot_service.update_config(bot, {"wa_enabled": "1" if enable else "0"})
    if enable and not (bot.state or {}).get("wa_started_at"):
        bot.state = {**(bot.state or {}), "wa_started_at": utcnow().isoformat()}  # o aquecimento começa aqui
    _log(db, request, user, "whatsapp_toggled", bot_id=bot.id, enabled=enable)
    db.commit()
    msg = "Envios para o WhatsApp ativados." if enable else "Envios para o WhatsApp pausados."
    if enable and not bot.is_active:
        msg += " Lembre de LIGAR o bot para os envios começarem."
    return _respond(db, bot_id, user, msg, enabled=enable)


class WaTestIn(BaseModel):
    group_id: str = Field(max_length=64)


@router.post("/bots/{bot_id}/whatsapp/test")
def wa_test(bot_id: int, body: WaTestIn, request: Request, user: ApiUser = Depends(api_superuser),
            db: Session = Depends(get_db)):
    bot = _bot(db, bot_id)
    group = next((t for t in bot_service.active_targets(bot, TargetChannel.WHATSAPP) if t.target_id == body.group_id),
                 None)
    if group is None:
        msg = "Escolha um dos grupos selecionados."
        raise _invalid(msg, "invalid_group", {"group_id": msg})
    try:
        with views.wa_client_factory() as client:
            client.send_text(bot.wa_instance, group.target_id,
                             "Teste de conexão do bot de ofertas: tudo certo por aqui.")
    except WhatsAppError as exc:
        raise err(502, f"Falha no envio: {exc}", "whatsapp_send_failed") from exc
    _log(db, request, user, "whatsapp_test_sent", bot_id=bot.id, group=group.target_id)
    db.commit()
    return {"message": f"Mensagem de teste enviada para “{group.name}”."}
