"""API v1 do app: Lojas e APIs, Estatísticas, Histórico, Minha conta e Acessos da conta.

Mesmas telas e regras do painel (admin/views/offers.py, history.py, accounts.py e lgpd.py), em JSON.
Contrato em docs/API.md ("Lojas, estatísticas e conta"). Regras de api/v1.py: conta da vez (core/tenancy),
erros {"detail": {"message", "code"}} e auditoria com via="app". Validação (422) neste módulo vem com
`code` e a lista `errors` [{"field", "message"}].
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from admin import totp
from admin.auth import hash_password, verify_password
from api.deps import ApiUser, api_superuser, api_user, client_ip, unauthorized
from config import settings
from core import alert_service, google_auth, lgpd, settings_service, web_login
from core.alert_service import OFFERS_HEARTBEAT
from core.audit import log_event, utcnow
from core.tenancy import ALL_ACCOUNTS, PRIMARY_ACCOUNT_ID
from database import get_db
from models import AccessLog, Account, AdminUser, ApiToken, OfferBot

# --------------------------------------------------------------------------- #
# Erros
# --------------------------------------------------------------------------- #
_PT = {"missing": "Campo obrigatório.", "string_type": "Precisa ser um texto.", "bool_type": "Use true ou false.",
       "bool_parsing": "Use true ou false.", "int_type": "Precisa ser um número inteiro.",
       "int_parsing": "Precisa ser um número inteiro.", "extra_forbidden": "Campo desconhecido.",
       "json_invalid": "JSON inválido.", "model_attributes_type": "Envie um objeto JSON.",
       "dict_type": "Envie um objeto JSON."}


def _field_name(loc) -> str:
    parts = [str(p) for p in loc if p not in ("body", "query", "path")]
    return ".".join(parts) or "body"


def _pt_message(e: dict) -> str:
    kind, ctx = e.get("type", ""), e.get("ctx") or {}
    if kind == "string_too_long":
        return f"Use no máximo {ctx.get('max_length')} caracteres."
    if kind == "string_too_short":
        return f"Use pelo menos {ctx.get('min_length')} caracteres."
    if kind in ("greater_than_equal", "less_than_equal", "greater_than", "less_than"):
        return "Valor fora do permitido."
    return _PT.get(kind, "Valor inválido.")


class _AppRoute(APIRoute):
    """422 de validação no formato do app: {"detail": {"message", "code": "invalid", "errors": [...]}}."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def route(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                errors = [{"field": _field_name(e.get("loc", ())), "message": _pt_message(e)} for e in exc.errors()]
                return JSONResponse(status_code=422, content={"detail": {
                    "message": "Confira os dados enviados.", "code": "invalid", "errors": errors}})

        return route


router = APIRouter(prefix="/api/v1", tags=["app"], route_class=_AppRoute)


def err(status: int, message: str, code: str, **extra) -> HTTPException:
    return HTTPException(status, detail={"message": message, "code": code, **extra})


def invalid(message: str, code: str, errors: list[dict] | None = None) -> HTTPException:
    return err(422, message, code, errors=errors if errors is not None else [{"field": "body", "message": message}])


def money(value) -> str | None:
    return None if value is None else str(Decimal(value).quantize(Decimal("0.01")))


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _audit(db: Session, request: Request, user: ApiUser, action: str, **details) -> None:
    log_event(db, action, admin_user_id=user.admin_id, ip_address=client_ip(request), via="app", **details)


def _me_admin(db: Session, user: ApiUser, lock: bool = False) -> AdminUser:
    admin = db.get(AdminUser, user.admin_id, with_for_update=lock, execution_options={ALL_ACCOUNTS: True})
    if admin is None:
        raise unauthorized()
    return admin


# --------------------------------------------------------------------------- #
# Lojas e APIs (site: /admin/offers/settings)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class StoreField:
    key: str
    label: str
    kind: str = "text"              # text | secret | select | url
    max_length: int = 64
    keyboard: str = "text"          # text | number | url
    placeholder: str = ""
    hint: str = ""
    options: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Store:
    key: str
    name: str
    icon: str
    description: str
    help_anchor: str
    fields: tuple[StoreField, ...]
    notes: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()
    oauth: bool = False


def _stores() -> tuple[Store, ...]:
    from offers import amazon

    return (
        Store("mercadolivre", "Mercado Livre", "key",
              "Crie uma aplicação em developers.mercadolivre.com.br e copie o App ID e a Secret Key.", "mercadolivre",
              (StoreField("ml_app_id", "App ID (Client ID)", keyboard="number", placeholder="1234567890123456"),
               StoreField("ml_secret_key", "Secret Key (Client Secret)", "secret", 128,
                          placeholder="Cole a Secret Key")),
              notes=("O Mercado Livre não tem API para gerar link de afiliado: gere no Linkbuilder e cole na oferta, "
                     "ou cole o link meli.la na conversa com o bot de ofertas.",)),
        Store("shopee", "Shopee", "tag",
              "Em affiliate.shopee.com.br → Open API, copie o AppID e a Senha. O acesso à Open API precisa estar "
              "liberado na sua conta de afiliado.", "shopee",
              (StoreField("shopee_app_id", "AppID", keyboard="number", placeholder="18300000000"),
               StoreField("shopee_secret", "Senha (Secret)", "secret", 128, placeholder="Cole a Senha da API")),
              notes=("Na Shopee o link de afiliado vem pronto da API, já com a sua comissão: não precisa colar nada.",)),
        Store("amazon", "Amazon", "package",
              "Em associados.amazon.com.br → Ferramentas → Creators API → Criar credencial, copie o Credential ID, o "
              "Credential Secret e a versão. O Partner Tag é o seu ID de associado (termina em -20).", "amazon",
              (StoreField("amazon_credential_id", "Credential ID", max_length=128,
                          placeholder="amzn1.application-oa2-client..."),
               StoreField("amazon_secret", "Credential Secret", "secret", 256, placeholder="Cole o Credential Secret"),
               StoreField("amazon_partner_tag", "Partner Tag", placeholder="meusite-20", hint="seu ID de associado"),
               StoreField("amazon_version", "Versão da credencial", "select", 8,
                          options=tuple(amazon.VERSIONS.items()))),
              notes=("O link de afiliado vem pronto da API, já com o seu Partner Tag.",
                     "A Amazon só libera a Creators API para associados com vendas qualificadas recentes: se o teste "
                     "disser “acesso negado”, é isso.")),
        Store("tiktok", "TikTok Shop", "play",
              "Usa a API de afiliado criador do TikTok Shop. São dois passos: cadastrar o app (uma vez) e conectar a "
              "sua conta de criador.", "tiktok",
              (StoreField("tiktok_app_key", "App Key", placeholder="6abc123..."),
               StoreField("tiktok_app_secret", "App Secret", "secret", 128, placeholder="Cole o App Secret"),
               StoreField("tiktok_auth_url", "Link de autorização do app", "url", 500, keyboard="url",
                          placeholder="https://services.tiktokshop.com/open/authorize?service_id=...",
                          hint="copie do Partner Center (começa com https://)")),
              notes=("O bot só publica produtos com o seu link de afiliado gerado pela API.",
                     "A API de afiliado do TikTok Shop está em fase beta e o suporte ao Brasil ainda não está "
                     "confirmado na documentação: o Testar mostra a resposta real do TikTok para a sua conta."),
              steps=("Em partner.tiktokshop.com, crie um app com as permissões de afiliado / criador.",
                     "No app, cadastre o endereço de retorno (redirect) que aparece abaixo.",
                     "Copie o App Key, o App Secret e o link de autorização do app e salve.",
                     "Toque em Conectar conta de criador e autorize com a conta de criador afiliado do TikTok Shop."),
              oauth=True),
        Store("aliexpress", "AliExpress", "package",
              "Em portals.aliexpress.com (programa de afiliados) crie um app da API de afiliados e copie a App Key e "
              "o App Secret. O Tracking ID é o ID de rastreio do seu portal de afiliado.", "aliexpress",
              (StoreField("aliexpress_app_key", "App Key", placeholder="123456"),
               StoreField("aliexpress_app_secret", "App Secret", "secret", 128, placeholder="Cole o App Secret"),
               StoreField("aliexpress_tracking_id", "Tracking ID", placeholder="meu_tracking",
                          hint="ID de rastreio do seu portal de afiliado")),
              notes=("O link de afiliado vem pronto da API, já com o seu Tracking ID: não precisa colar nada.",
                     "A integração foi escrita pela documentação pública e ainda não foi validada com uma conta "
                     "real: se o Testar mostrar erro, copie a mensagem e avise o suporte.")),
    )


def _store(key: str) -> Store:
    found = next((s for s in _stores() if s.key == key), None)
    if found is None:
        raise err(404, "Loja não encontrada.", "not_found")
    return found


TIKTOK_CALLBACK = "/admin/offers/tiktok/callback"


def _status(store: Store, v: dict[str, str]) -> tuple[str, str]:
    if store.key == "tiktok":
        if v.get("tiktok_refresh_token"):
            return "connected", "conectado"
        if v.get("tiktok_app_key") and v.get("tiktok_app_secret"):
            return "app_saved", "app salvo · falta conectar"
        return "not_configured", "não configurado"
    needed = {"mercadolivre": ("ml_app_id", "ml_secret_key"), "shopee": ("shopee_app_id", "shopee_secret"),
              "amazon": ("amazon_credential_id", "amazon_secret", "amazon_partner_tag"),
              "aliexpress": ("aliexpress_app_key", "aliexpress_app_secret", "aliexpress_tracking_id")}[store.key]
    return ("configured", "configurado") if all(v.get(k) for k in needed) else ("not_configured", "não configurado")


def _store_out(store: Store, v: dict[str, str], can_edit: bool) -> dict:
    status, label = _status(store, v)
    fields = []
    for f in store.fields:
        item: dict[str, Any] = {"key": f.key, "label": f.label, "type": f.kind, "max_length": f.max_length,
                                "keyboard": f.keyboard, "placeholder": f.placeholder, "hint": f.hint or None}
        if f.kind == "secret":
            mask = settings_service.mask(v.get(f.key, ""))
            item.update(value=None, saved=bool(mask), mask=mask or None,
                        placeholder=f"Salvo ({mask}). Deixe vazio para manter" if mask else f.placeholder)
        else:
            value = v.get(f.key, "")
            if f.key == "amazon_version":
                value = value or "3.1"
            item["value"] = value if can_edit else None
        if f.options:
            item["options"] = [{"value": k, "label": lbl} for k, lbl in f.options]
        fields.append(item)
    out = {
        "key": store.key, "name": store.name, "icon": store.icon, "status": status, "status_label": label,
        "configured": status in ("configured", "connected"), "description": store.description,
        "help_url": f"{settings.public_base_url}/admin/ajuda#{store.help_anchor}", "notes": list(store.notes),
        "fields": fields,
        "actions": {"save": can_edit, "test": can_edit and (store.key != "tiktok" or status == "connected"),
                    "connect": False, "disconnect": False},
        "oauth": None,
    }
    if store.oauth:
        ready = bool(v.get("tiktok_app_key") and v.get("tiktok_app_secret") and v.get("tiktok_auth_url"))
        out["actions"].update(connect=can_edit and ready, disconnect=can_edit and status == "connected")
        out["oauth"] = {"connected": status == "connected", "account_name": v.get("tiktok_creator") or None,
                        "ready": ready, "redirect_uri": settings.public_base_url + TIKTOK_CALLBACK,
                        "steps": list(store.steps)}
    return out


@router.get("/stores")
def stores(user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    """Lojas (contas de afiliado) da conta, com situação e formulário. Segredos só mascarados."""
    v = settings_service.get_all(db)
    return {"can_edit": user.is_superuser,
            "offers_module_online": alert_service.bot_online(v, key=OFFERS_HEARTBEAT),
            "secrets_note": "As chaves secretas ficam criptografadas e nunca são exibidas de novo.",
            "items": [_store_out(s, v, user.is_superuser) for s in _stores()]}


def _check_value(key: str, value: str) -> str | None:
    from offers import amazon

    if key in ("ml_app_id", "shopee_app_id") and value and not value.isdigit():
        return f"O App ID {'da Shopee' if key == 'shopee_app_id' else 'do Mercado Livre'} é numérico."
    if key == "amazon_partner_tag" and value and not amazon.valid_tag(value):
        return "Partner Tag inválido: use o seu ID de associado, no formato meusite-20."
    if key == "amazon_version" and value not in amazon.VERSIONS:
        return "Versão inválida."
    if key == "tiktok_auth_url" and value and not value.startswith("https://"):
        return "O link de autorização precisa começar com https:// (copie do Partner Center)."
    return None


def _validate_store(store: Store, body: dict[str, Any]) -> dict[str, str]:
    """Só os campos enviados. Segredo vazio = mantém o atual (como no site)."""
    known = {f.key: f for f in store.fields}
    errors, values = [], {}
    for key, raw in body.items():
        f = known.get(key)
        if f is None:
            errors.append({"field": key, "message": "Campo desconhecido para esta loja."})
            continue
        if raw is not None and not isinstance(raw, str):
            errors.append({"field": key, "message": "Precisa ser um texto."})
            continue
        value = (raw or "").strip()
        if len(value) > f.max_length:
            errors.append({"field": key, "message": f"Use no máximo {f.max_length} caracteres."})
        elif f.kind == "secret" and not value:
            continue
        elif problem := _check_value(key, value):
            errors.append({"field": key, "message": problem})
        else:
            values[key] = value
    if errors:
        raise invalid(" ".join(e["message"] for e in errors), "invalid", errors)
    return values


SAVED = {"mercadolivre": "Credenciais do Mercado Livre salvas. Valem para todos os bots de ofertas.",
         "shopee": "Credenciais da Shopee salvas. Valem para todos os bots de ofertas.",
         "amazon": "Credenciais da Amazon salvas. Valem para todos os bots de ofertas.",
         "aliexpress": "Credenciais da AliExpress salvas. Valem para todos os bots de ofertas.",
         "tiktok": "App do TikTok Shop salvo. Agora toque em “Conectar conta de criador”."}


@router.post("/stores/tiktok/connect")
def tiktok_connect(request: Request, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    """Link de uso único (60 s) que abre o site já logado e segue para a autorização do TikTok.
    O TikTok volta para o site (redirect_uri), que conclui a conexão. Depois, o app relê GET /stores."""
    v = settings_service.get_all(db)
    if not (v.get("tiktok_app_key") and v.get("tiktok_app_secret") and v.get("tiktok_auth_url")):
        raise err(409, "Preencha o App Key, o App Secret e o link de autorização do TikTok Shop e salve.",
                  "tiktok_not_configured")
    next_path = "/admin/offers/tiktok/connect"
    ip = client_ip(request)
    token, row = web_login.issue(db, admin_user_id=user.admin_id, account_id=user.account_id, next_path=next_path,
                                 ip=ip)
    log_event(db, "app_web_session_issued", admin_user_id=user.admin_id, ip_address=ip, next=next_path,
              api_token_id=user.token_id, via="app")
    db.commit()
    return {"url": f"{settings.public_base_url}/admin/app-login?t={token}", "expires_at": iso(row.expires_at),
            "redirect_uri": settings.public_base_url + TIKTOK_CALLBACK}


class CodeIn(BaseModel):
    code: str = Field(min_length=1, max_length=500,
                      description="Código, ou o endereço inteiro que o TikTok mostrou depois de autorizar")


@router.post("/stores/tiktok/code")
def tiktok_code(body: CodeIn, request: Request, user: ApiUser = Depends(api_superuser),
                db: Session = Depends(get_db)):
    """Plano B: o app envia o código (ou o endereço inteiro com ?code=) que o TikTok mostrou."""
    from admin.views import offers as views
    from offers import bots as bot_service
    from offers import tiktok
    from offers.tiktok import TikTokError

    m = re.search(r"[?&]code=([^&#\s]+)", body.code)
    code = m.group(1) if m else body.code.strip()
    v = settings_service.get_all(db)
    db.rollback()
    try:
        tokens = tiktok.exchange_code(v.get("tiktok_app_key", ""), v.get("tiktok_app_secret", ""), code,
                                      transport=views.tiktok_transport)
    except TikTokError as exc:
        raise invalid(str(exc), "tiktok_failed", [{"field": "code", "message": str(exc)}]) from exc
    bot_service.save_tiktok_tokens(db, tokens, user.admin_id)
    _audit(db, request, user, "tiktok_connected")
    db.commit()
    who = f" ({tokens['name']})" if tokens.get("name") else ""
    return {"message": f"Conta do TikTok Shop conectada{who}. Ligue o TikTok Shop na aba Busca e filtros de cada bot.",
            "store": _store_out(_store("tiktok"), settings_service.get_all(db), True)}


@router.post("/stores/tiktok/disconnect")
def tiktok_disconnect(request: Request, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    settings_service.set_values(db, {"tiktok_access_token": "", "tiktok_refresh_token": "",
                                     "tiktok_access_expires": "", "tiktok_creator": ""}, user.admin_id)
    _audit(db, request, user, "tiktok_disconnected")
    db.commit()
    return {"message": "Conta do TikTok Shop desconectada.",
            "store": _store_out(_store("tiktok"), settings_service.get_all(db), True)}


@router.post("/stores/{store_key}")
def store_save(store_key: str, request: Request, body: dict[str, Any] = Body(...),
               user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    """Salva só os campos enviados (as chaves de `fields`). Segredo vazio ou ausente mantém o atual."""
    store = _store(store_key)
    values = _validate_store(store, body)
    secret_keys = {f.key for f in store.fields if f.kind == "secret"}
    if values:
        settings_service.set_values(db, values, user.admin_id)
        _audit(db, request, user, "store_credentials_saved", store=store.key,
               secret_changed=bool(secret_keys & values.keys()), fields=sorted(values))
        db.commit()
    return {"message": SAVED[store.key], "store": _store_out(store, settings_service.get_all(db), True)}


@router.post("/stores/{store_key}/test")
def store_test(store_key: str, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    """Testa a conexão com a loja usando as credenciais salvas (o mesmo teste do botão Testar do site)."""
    from admin.views.offers import _test_stores
    from offers import bots as bot_service
    from offers import config as offer_config

    store = _store(store_key)
    cfg = offer_config.parse({}, **bot_service.store_kwargs(settings_service.get_all(db)))
    db.rollback()
    results = _test_stores(cfg, store.key == "mercadolivre", store.key == "shopee", store.key == "amazon",
                           store.key == "tiktok", store.key == "aliexpress")
    return {"store": store.key, "ok": all(r["ok"] for r in results), "results": results}


# --------------------------------------------------------------------------- #
# Estatísticas (site: /admin/offers/stats)
# --------------------------------------------------------------------------- #
def _summary(s: dict | None) -> dict | None:
    if s is None:
        return None
    return {"orders": s["orders"], "commission": money(s["commission"]), "cancelled": s["cancelled"],
            "by_status": [{"label": lbl, "count": n} for lbl, n in s["by_status"]],
            "daily": [{"day": d.isoformat(), "orders": n, "commission": money(c)} for d, (n, c) in s["days"]],
            "groups": [{"bot": g[0], "channel": g[1], "hour": g[2], "orders": n, "commission": money(c)}
                       for g, n, c in s["groups"]],
            "tracked": s["tracked"],
            "products": [{"name": name, "qty": q, "commission": money(c)} for name, q, c in s["products"]]}


def _shopee_block(db: Session, report, days: int) -> dict | None:
    """null = Shopee não configurada. available=false = ainda não deu para ler o relatório (veja `error`)."""
    from admin.views.offers import shopee_summary

    if report is None:
        return None
    return {"available": report.available, "error": report.error, "updated_at": iso(report.fetched_at),
            "today": _summary(shopee_summary(db, report, 1)), "period": _summary(shopee_summary(db, report, days))}


@router.get("/stats")
def stats(bot: int | None = None, days: int = Query(30, ge=1, le=366), user: ApiUser = Depends(api_user),
          db: Session = Depends(get_db)):
    """Tudo da tela Estatísticas. `days` vale 7, 30 ou 90 (outro valor vira 30, como no site)."""
    from admin.views.offers import shopee_report_for
    from offers import stats as offer_stats

    bots = db.scalars(select(OfferBot).order_by(OfferBot.id)).all()
    current = next((b for b in bots if b.id == bot), None)
    if bot is not None and current is None:
        raise err(404, "Bot não encontrado.", "not_found")
    s = offer_stats.build(db, current.id if current else None, days, utcnow())
    report = shopee_report_for(db)
    names = dict(offer_stats.STORES)
    return {
        "bot_id": current.id if current else None, "days": s.days, "periods": list(offer_stats.PERIODS),
        "bots": [{"id": b.id, "name": b.name} for b in bots],
        "stores": [{"key": k, "label": lbl} for k, lbl in offer_stats.STORES],
        "totals": {"telegram": s.total, "whatsapp": s.wa_total, "avg_discount": s.avg_discount,
                   "suspicious": s.suspicious},
        "daily": [{"day": b.day.isoformat(), "total": b.total, "by_store": {seg.store: seg.count for seg in b.segments}}
                  for b in s.bars],
        "by_store": [{"key": h.store, "label": h.label, "count": h.count, "pct": h.width} for h in s.stores],
        "types": [{"label": h.label, "count": h.count, "pct": h.width} for h in s.types],
        "by_bot": None if current else [{"label": h.label, "count": h.count, "pct": h.width} for h in s.bots],
        "top": [{"offer_id": o.id, "title": o.title, "price": money(o.price), "store": o.platform,
                 "store_name": names.get(o.platform, o.platform), "discount_pct": o.discount_pct,
                 "image_url": o.image_url, "product_url": o.product_url} for o in s.top],
        "shopee": _shopee_block(db, report, s.days),
    }


@router.post("/stats/shopee-refresh")
def stats_shopee_refresh(days: int = Query(30, ge=1, le=366), user: ApiUser = Depends(api_user),
                         db: Session = Depends(get_db)):
    """Lê de novo o relatório da Shopee agora (sem esperar o cache de 15 minutos)."""
    from admin.views.offers import shopee_report_for
    from offers import stats as offer_stats

    report = shopee_report_for(db, force=True)
    if report is None:
        raise err(409, "Configure a Shopee em Lojas e APIs para ver os pedidos e a comissão.", "shopee_not_configured")
    if report.error:
        raise err(502, f"Não consegui ler o relatório da Shopee: {report.error}", "shopee_report_failed")
    return {"message": "Resultado da Shopee atualizado.",
            "shopee": _shopee_block(db, report, days if days in offer_stats.PERIODS else 30)}


# --------------------------------------------------------------------------- #
# Histórico (site: /admin/logs)
# --------------------------------------------------------------------------- #
@router.get("/history")
def history(action: str = Query("", max_length=64), page: int = Query(1, ge=1, le=100000),
            user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    """Registro de ações da conta, do mais novo para o mais antigo (50 por página). Filtro: `action`."""
    from admin.common import paginate

    stmt = select(AccessLog).options(selectinload(AccessLog.user), selectinload(AccessLog.admin_user)) \
        .order_by(AccessLog.id.desc())
    if action:
        stmt = stmt.where(AccessLog.action == action)
    logs, pager = paginate(db, stmt, page)
    actions = db.scalars(select(AccessLog.action).distinct().order_by(AccessLog.action)).all()
    return {**pager, "action": action or None, "actions": list(actions), "items": [{
        "id": log.id, "created_at": iso(log.created_at), "action": log.action,
        "user": {"id": log.user_id, "name": log.user.display_name} if log.user else None,
        "admin": {"id": log.admin_user_id, "username": log.admin_user.username} if log.admin_user else None,
        "order_id": log.order_id, "ip_address": log.ip_address, "details": log.details,
    } for log in logs]}


# --------------------------------------------------------------------------- #
# Minha conta (site: /admin/account)
# --------------------------------------------------------------------------- #
def _account_out(db: Session, admin: AdminUser) -> dict:
    from admin.common import sales_username

    acct = db.get(Account, admin.account_id)
    v = settings_service.get_all(db)
    code = alert_service.current_link_code(v)
    env_ids = sorted(settings.admin_telegram_ids) if admin.account_id == PRIMARY_ACCOUNT_ID else []
    return {
        "user": {"id": admin.id, "username": admin.username, "email": admin.email,
                 "is_superuser": admin.is_superuser, "role": "Superusuário" if admin.is_superuser else "Operador",
                 "last_login_at": iso(admin.last_login_at)},
        "data": {"name": acct.name, "email": acct.email or admin.email, "phone": lgpd.masked_phone(acct.phone) or None,
                 "document_kind": acct.document_kind, "document": lgpd.masked_document(acct) or None,
                 "terms_version": admin.terms_version, "terms_accepted_at": iso(admin.terms_accepted_at),
                 "can_edit": admin.is_superuser,
                 "terms_url": f"{settings.public_base_url}/termos",
                 "privacy_url": f"{settings.public_base_url}/privacidade"},
        "deletion": {"requested_at": iso(acct.deletion_requested_at),
                     "can_request": admin.is_superuser and not acct.is_platform},
        "two_factor": {"enabled": admin.totp_enabled, "recommended": admin.is_superuser and not admin.totp_enabled},
        "google": {"available": bool(settings.google_audiences), "linked": bool(admin.google_sub),
                   "email": admin.google_email},
        "apple": {"linked": bool(admin.apple_sub), "email": admin.apple_email},
        "telegram": {"linked_ids": sorted(alert_service.linked_admin_ids(v)), "env_ids": env_ids,
                     "can_unlink": admin.is_superuser, "bot_username": sales_username(db) or None,
                     "link_code": {"code": code["code"], "expires_at": code["expires"],
                                   "command": f"/vincular {code['code']}"} if code else None},
        "alerts": {"enabled": v.get("alerts_enabled") == "1",
                   "daily_summary_hour": int(v.get("daily_summary_hour") or 21)} if admin.is_superuser else None,
    }


@router.get("/account")
def account(user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    """Tudo da tela Minha conta. Os aparelhos ficam em GET /devices."""
    return _account_out(db, _me_admin(db, user))


class PasswordIn(BaseModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


@router.post("/account/password")
def account_password(body: PasswordIn, request: Request, user: ApiUser = Depends(api_user),
                     db: Session = Depends(get_db)):
    """Troca a senha. Encerra o app nos OUTROS aparelhos (este continua logado)."""
    admin = _me_admin(db, user, lock=True)
    if not verify_password(admin.password_hash, body.current_password):
        raise invalid("Senha atual incorreta.", "invalid_password",
                      [{"field": "current_password", "message": "Senha atual incorreta."}])
    try:
        admin.password_hash = hash_password(body.new_password)
    except ValueError as exc:
        raise invalid(str(exc), "weak_password", [{"field": "new_password", "message": str(exc)}]) from exc
    ended = db.execute(
        update(ApiToken).where(ApiToken.admin_user_id == admin.id, ApiToken.revoked_at.is_(None),
                               ApiToken.id != user.token_id)
        .values(revoked_at=utcnow()).execution_options(**{ALL_ACCOUNTS: True})).rowcount or 0
    _audit(db, request, user, "admin_password_changed", app_sessions_ended=ended)
    db.commit()
    return {"message": "Senha alterada." + (" O app vai pedir login de novo nos outros aparelhos." if ended else ""),
            "app_sessions_ended": ended}


class DataIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(None, max_length=120)
    phone: str | None = Field(None, max_length=30)
    document: str | None = Field(None, max_length=30, description="CPF ou CNPJ")


@router.patch("/account/data")
def account_data(body: DataIn, request: Request, user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    """Corrige nome / razão social, celular e CPF/CNPJ (só o administrador principal). Vazio ou ausente = mantém."""
    if not user.is_superuser:
        raise err(403, "Só o administrador principal da conta altera os dados de cadastro.", "forbidden")
    account = db.get(Account, user.account_id, with_for_update=True)
    errors = []
    if body.name and body.name.strip():
        account.name = body.name.strip()[:120]
    for key, raw, apply in (("phone", body.phone, lambda val: setattr(account, "phone", lgpd.parse_phone(val))),
                            ("document", body.document, lambda val: lgpd.set_document(account, val))):
        if raw and raw.strip():
            try:
                apply(raw)
            except lgpd.InvalidData as exc:
                errors.append({"field": key, "message": str(exc)})
    if errors:
        db.rollback()
        raise invalid(" ".join(e["message"] for e in errors), "invalid_data", errors)
    _audit(db, request, user, "account_data_updated", phone=bool(body.phone and body.phone.strip()),
           document=bool(body.document and body.document.strip()))
    db.commit()
    return _account_out(db, _me_admin(db, user))


# ---- verificação em duas etapas ---------------------------------------------
SETUP_TTL = 600   # segundos para confirmar o código depois de ver o QR


class TwoFactorConfirmIn(BaseModel):
    setup_token: str = Field(max_length=1000)
    code: str = Field(max_length=12)


class TwoFactorDisableIn(BaseModel):
    password: str = Field(max_length=256)
    code: str = Field(max_length=12)


@router.post("/account/2fa/setup")
def two_factor_setup(user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    """Gera o segredo (ainda não liga). Mostre o QR do `otpauth_uri` e confirme em /account/2fa/confirm."""
    admin = _me_admin(db, user)
    if admin.totp_enabled:
        raise err(409, "A verificação em duas etapas já está ligada.", "2fa_already_enabled")
    secret = totp.new_secret()
    expires = int(time.time()) + SETUP_TTL
    token = settings_service.encrypt(json.dumps({"a": admin.id, "s": secret, "e": expires}))
    return {"secret": secret, "secret_formatted": totp.format_secret(secret),
            "otpauth_uri": totp.provisioning_uri(secret, admin.username), "setup_token": token,
            "expires_at": datetime.fromtimestamp(expires, UTC).isoformat()}


@router.post("/account/2fa/confirm")
def two_factor_confirm(body: TwoFactorConfirmIn, request: Request, user: ApiUser = Depends(api_user),
                       db: Session = Depends(get_db)):
    admin = _me_admin(db, user, lock=True)
    if admin.totp_enabled:
        raise err(409, "A verificação em duas etapas já está ligada.", "2fa_already_enabled")
    try:
        data = json.loads(settings_service.decrypt(body.setup_token) or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict) or data.get("a") != admin.id or not data.get("s") \
            or int(data.get("e") or 0) < time.time():
        msg = "A configuração expirou. Comece de novo."
        raise invalid(msg, "setup_expired", [{"field": "setup_token", "message": msg}])
    step = totp.verify(data["s"], body.code)
    if step is None:
        msg = "Código inválido. Confira se o horário do celular está automático e tente de novo."
        raise invalid(msg, "2fa_invalid", [{"field": "code", "message": msg}])
    admin.totp_secret, admin.totp_enabled, admin.totp_last_step = totp.store(data["s"]), True, step
    _audit(db, request, user, "admin_2fa_enabled")
    db.commit()
    return {"message": "Verificação em duas etapas ativada. Nos próximos logins o código do aplicativo será pedido.",
            "account": _account_out(db, admin)}


@router.post("/account/2fa/disable")
def two_factor_disable(body: TwoFactorDisableIn, request: Request, user: ApiUser = Depends(api_user),
                       db: Session = Depends(get_db)):
    admin = _me_admin(db, user, lock=True)
    if not admin.totp_enabled:
        raise err(409, "A verificação em duas etapas não está ligada.", "2fa_not_enabled")
    step = totp.verify(totp.load(admin.totp_secret), body.code, last_step=admin.totp_last_step)
    if not verify_password(admin.password_hash, body.password) or step is None:
        raise invalid("Senha ou código incorretos.", "invalid_password_or_code")
    admin.totp_enabled, admin.totp_secret, admin.totp_last_step = False, None, None
    _audit(db, request, user, "admin_2fa_disabled")
    db.commit()
    return {"message": "Verificação em duas etapas desativada.", "account": _account_out(db, admin)}


# ---- Google -----------------------------------------------------------------
class GoogleLinkIn(BaseModel):
    id_token: str = Field(max_length=4096, description="idToken do google_sign_in")


@router.post("/account/google")
def google_link(body: GoogleLinkIn, request: Request, user: ApiUser = Depends(api_user),
                db: Session = Depends(get_db)):
    """Conecta a conta Google a este acesso (para entrar com Google no site e no app)."""
    if not settings.google_audiences:
        raise err(503, "O login com Google ainda não foi configurado no servidor.", "google_not_configured")
    try:
        ident = google_auth.verify_id_token(body.id_token, settings.google_audiences)
    except google_auth.GoogleAuthError as exc:
        raise invalid(str(exc), "google_invalid") from exc
    admin = _me_admin(db, user, lock=True)
    other = db.scalar(select(AdminUser).where(AdminUser.google_sub == ident.sub, AdminUser.id != admin.id),
                      execution_options={ALL_ACCOUNTS: True})
    if other is not None:
        raise err(409, "Esta conta Google já está ligada a outro acesso.", "google_in_use")
    admin.google_sub, admin.google_email = ident.sub, ident.email
    log_event(db, "admin_google_linked", admin_user_id=admin.id, ip_address=client_ip(request), by="app", via="app")
    db.commit()
    return {"message": f"Google conectado ({ident.email}). Agora você pode entrar com ele no site e no app.",
            "account": _account_out(db, admin)}


@router.delete("/account/google")
def google_unlink(request: Request, user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    admin = _me_admin(db, user, lock=True)
    admin.google_sub = admin.google_email = None
    _audit(db, request, user, "admin_google_unlinked")
    db.commit()
    return {"message": "Google desconectado. Para entrar, use usuário e senha.", "account": _account_out(db, admin)}


# ---- Telegram e alertas -----------------------------------------------------
@router.post("/account/telegram/code")
def telegram_code(user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    """Código de vínculo (15 min): o usuário envia `/vincular CÓDIGO` ao bot de vendas da conta."""
    db.rollback()
    alert_service.create_link_code(user.admin_id)
    return _account_out(db, _me_admin(db, user))


@router.delete("/account/telegram/{telegram_id}")
def telegram_unlink(telegram_id: int, request: Request, user: ApiUser = Depends(api_superuser),
                    db: Session = Depends(get_db)):
    ids = alert_service.linked_admin_ids(settings_service.get_all(db))
    if telegram_id not in ids:
        raise err(404, "Telegram não encontrado.", "not_found")
    settings_service.set_values(db, {"tg_admin_ids": json.dumps(sorted(ids - {telegram_id}))}, user.admin_id)
    _audit(db, request, user, "telegram_admin_unlinked", telegram_id=telegram_id)
    db.commit()
    return _account_out(db, _me_admin(db, user))


class AlertsIn(BaseModel):
    alerts_enabled: bool
    daily_summary_hour: int = Field(21, ge=0, le=23)


@router.put("/account/alerts")
def account_alerts(body: AlertsIn, request: Request, user: ApiUser = Depends(api_superuser),
                   db: Session = Depends(get_db)):
    settings_service.set_values(db, {"alerts_enabled": "1" if body.alerts_enabled else "0",
                                     "daily_summary_hour": str(body.daily_summary_hour)}, user.admin_id)
    _audit(db, request, user, "alerts_settings_saved", enabled=body.alerts_enabled, hour=body.daily_summary_hour)
    db.commit()
    return _account_out(db, _me_admin(db, user))


# --------------------------------------------------------------------------- #
# Acessos da conta (site: /admin/admins, só o administrador principal)
# --------------------------------------------------------------------------- #
ROLES = [{"key": "operator", "label": "Operador", "description": "Consulta tudo, bloqueia usuários e encerra acessos."},
         {"key": "superuser", "label": "Superusuário",
          "description": "Também gerencia lojas, bots de ofertas, conteúdos e administradores."}]
USERNAME_RE = re.compile(r"[a-z0-9_.-]{3,64}")


def _admin_out(a: AdminUser, me: int) -> dict:
    return {"id": a.id, "username": a.username, "email": a.email, "is_superuser": a.is_superuser,
            "role": "superuser" if a.is_superuser else "operator",
            "role_label": "Superusuário" if a.is_superuser else "Operador", "is_active": a.is_active,
            "last_login_at": iso(a.last_login_at), "created_at": iso(a.created_at), "is_me": a.id == me,
            "can_toggle": a.id != me}


@router.get("/admins")
def admins(user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    rows = db.scalars(select(AdminUser).order_by(AdminUser.id)).all()
    return {"items": [_admin_out(a, user.admin_id) for a in rows], "roles": ROLES,
            "password_rule": "Mínimo 10 caracteres, misturando letras e números.",
            "username_rule": "3 a 64 caracteres: letras, números, _ . -"}


class AdminIn(BaseModel):
    username: str = Field(max_length=64)
    email: str = Field("", max_length=255)
    password: str = Field(max_length=256)
    is_superuser: bool = False


@router.post("/admins", status_code=201)
def admin_create(body: AdminIn, request: Request, user: ApiUser = Depends(api_superuser),
                 db: Session = Depends(get_db)):
    username = body.username.strip().lower()
    if not USERNAME_RE.fullmatch(username):
        msg = "Usuário inválido (3-64 caracteres: letras, números, _ . -)."
        raise invalid(msg, "invalid_username", [{"field": "username", "message": msg}])
    try:
        new = AdminUser(username=username, email=body.email.strip().lower() or None,
                        password_hash=hash_password(body.password), is_superuser=body.is_superuser)
    except ValueError as exc:
        raise invalid(str(exc), "weak_password", [{"field": "password", "message": str(exc)}]) from exc
    try:
        db.add(new)
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise err(409, "Usuário ou e-mail já cadastrado.", "already_exists") from exc
    _audit(db, request, user, "admin_created", target_admin_id=new.id, superuser=new.is_superuser)
    db.commit()
    return _admin_out(new, user.admin_id)


class AdminPatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    is_active: bool


@router.patch("/admins/{admin_id}")
def admin_update(admin_id: int, body: AdminPatchIn, request: Request, user: ApiUser = Depends(api_superuser),
                 db: Session = Depends(get_db)):
    """Ativa ou desativa um acesso da conta (não vale para o próprio acesso)."""
    target = db.get(AdminUser, admin_id, with_for_update=True)
    if target is None:
        raise err(404, "Administrador não encontrado.", "not_found")
    if target.id == user.admin_id:
        raise err(409, "Você não pode desativar sua própria conta.", "cannot_change_self")
    if target.is_active != body.is_active:
        target.is_active = body.is_active
        _audit(db, request, user, "admin_toggled", target_admin_id=target.id, is_active=target.is_active)
    db.commit()
    return _admin_out(target, user.admin_id)
