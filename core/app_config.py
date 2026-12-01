"""Configuração remota do app (GET /api/v1/app/config).

O app lê ao abrir: versão mínima (abaixo dela, pede para atualizar), última versão, links das lojas,
aviso de manutenção, quais telas ficam ligadas e o menu de atalhos para telas que só existem no site.

Os valores iniciais vêm do .env (APP_MIN_VERSION, APP_LATEST_VERSION, APP_STORE_ANDROID, APP_STORE_IOS).
A equipe da plataforma muda em Clientes da plataforma → Aplicativo, sem deploy nem reinício: o que for
salvo lá fica em platform_settings (chave "app_config") e vale por cima do .env.
"""
from __future__ import annotations

import json
import re

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from config import settings
from models import PlatformSetting

KEY = "app_config"
VERSION_RE = re.compile(r"^\d{1,4}(?:\.\d{1,4}){0,3}$")
MAX_MESSAGE = 500

# Telas do app que podem ser desligadas pelo painel (login com Google/Apple depende do servidor)
FEATURES: dict[str, str] = {
    "dashboard": "Início (painel)",
    "bots": "Bots",
    "offers": "Ofertas",
    "offer_import": "Postar pelo link",
    "finance": "Ganhos (financeiro)",
    "plan": "Meu plano",
    "account": "Minha conta",
}

# Atalhos para telas que o app não tem: abrem o painel já logado (POST /api/v1/web-session)
WEB_MENU: tuple[dict, ...] = (
    {"title": "Configurar bots", "icon": "bot", "path": "/admin/offers/bots"},
    {"title": "Lojas e APIs", "icon": "store", "path": "/admin/offers/settings"},
    {"title": "Estatísticas", "icon": "chart", "path": "/admin/offers/stats"},
    {"title": "Bot de vendas", "icon": "sales", "path": "/admin/sales-bot"},
    {"title": "Pedidos e vendas", "icon": "orders", "path": "/admin/orders"},
    {"title": "Cupons", "icon": "coupon", "path": "/admin/coupons"},
    {"title": "Histórico", "icon": "history", "path": "/admin/logs"},
    {"title": "Minha conta no site", "icon": "settings", "path": "/admin/account"},
    {"title": "Guia rápido", "icon": "help", "path": "/admin/ajuda"},
)


def _defaults() -> dict:
    return {"min_version": settings.app_min_version, "latest_version": settings.app_latest_version,
            "store_android": settings.app_store_android, "store_ios": settings.app_store_ios,
            "maintenance_message": "", "features_off": []}


def load(session: Session) -> dict:
    """Valores em vigor: .env + o que a plataforma salvou no painel."""
    values = _defaults()
    raw = session.scalar(select(PlatformSetting.value).where(PlatformSetting.key == KEY))
    if raw:
        try:
            saved = json.loads(raw)
        except ValueError:
            saved = {}
        if isinstance(saved, dict):
            values.update({k: v for k, v in saved.items() if k in values})
    return values


def save(session: Session, values: dict) -> None:
    """Grava (sem commit). Use validate() antes."""
    stmt = pg_insert(PlatformSetting).values(key=KEY, value=json.dumps(values, ensure_ascii=False))
    session.execute(stmt.on_conflict_do_update(index_elements=[PlatformSetting.key],
                                               set_={"value": stmt.excluded.value,
                                                     "updated_at": stmt.excluded.updated_at}))


def _version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in v.split("."))


def validate(*, min_version: str, latest_version: str, store_android: str, store_ios: str,
             maintenance_message: str, features_on: list[str]) -> tuple[dict, list[str]]:
    """Confere o formulário do painel. Devolve (valores, erros)."""
    errors = []
    values = {"min_version": min_version.strip(), "latest_version": latest_version.strip(),
              "store_android": store_android.strip(), "store_ios": store_ios.strip(),
              "maintenance_message": " ".join(maintenance_message.split())[:MAX_MESSAGE],
              "features_off": [k for k in FEATURES if k not in features_on]}
    for key, label in (("min_version", "Versão mínima"), ("latest_version", "Última versão")):
        if not VERSION_RE.match(values[key]):
            errors.append(f"{label}: use números separados por ponto (ex.: 1.0.0).")
    if not errors and _version_tuple(values["min_version"]) > _version_tuple(values["latest_version"]):
        errors.append("A versão mínima não pode ser maior que a última versão.")
    for key, label in (("store_android", "Link da Play Store"), ("store_ios", "Link da App Store")):
        url = values[key]
        if url and (not url.startswith("https://") or len(url) > 500 or any(c.isspace() for c in url)):
            errors.append(f"{label}: use um endereço https:// (ou deixe vazio).")
    return values, errors


def public(session: Session) -> dict:
    """Resposta de GET /api/v1/app/config."""
    v = load(session)
    base = settings.public_base_url
    off = set(v.get("features_off") or [])
    features = {k: k not in off for k in FEATURES}
    features["google_login"] = bool(settings.google_audiences)
    features["apple_login"] = settings.apple_login_enabled
    return {
        "min_version": v["min_version"],
        "latest_version": v["latest_version"],
        "store_urls": {"android": v["store_android"] or None, "ios": v["store_ios"] or None},
        "maintenance_message": v["maintenance_message"] or None,
        "features": features,
        "web_menu": [dict(item) for item in WEB_MENU],
        "web_base_url": base,
        "terms_url": f"{base}/termos",
        "privacy_url": f"{base}/privacidade",
    }
