"""Utilidades compartilhadas pelas telas do painel (templates, flash, paginação, auditoria)."""
from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from math import ceil
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from admin.auth import (
    client_ip,
    get_csrf_token,
)
from config import BASE_DIR, settings
from core.audit import log_event, utcnow
from models import (
    AdminUser,
)
from sales.texts import brl

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
TZ = ZoneInfo(settings.display_timezone)
PER_PAGE = 50
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _fmt_dt(value) -> str:
    return value.astimezone(TZ).strftime("%d/%m/%Y %H:%M") if value else "—"


def _fmt_ago(value) -> str:
    """'há 5 min', 'em 12 min', 'há 3 h', 'há 2 dias' (ou data, se for longe)."""
    if not value:
        return "—"
    secs = (value - utcnow()).total_seconds()
    future, secs = secs > 0, abs(secs)
    if secs < 60:
        return "agora"
    if secs < 3600:
        txt = f"{int(secs // 60)} min"
    elif secs < 86400:
        txt = f"{int(secs // 3600)} h"
    elif secs < 7 * 86400:
        days = int(secs // 86400)
        txt = f"{days} dia{'s' if days != 1 else ''}"
    else:
        return _fmt_dt(value)
    return f"em {txt}" if future else f"há {txt}"


def current_account(db):
    """Conta (cliente) em uso nesta requisição."""
    from core import tenancy
    from models import Account

    return db.get(Account, tenancy.account_or_primary())


def sales_username(db) -> str:
    """@ do bot de vendas da conta da vez (vazio se ela ainda não cadastrou)."""
    from sales import account_config

    return account_config.for_account(db).bot_username


def current_plan(db):
    from core import plans

    account = current_account(db)
    return plans.for_account(account)


templates.env.filters["preco"] = lambda v: (f"{v:.2f}".replace(".", ",")[:-3] if v == int(v) else f"{v:.2f}".replace(".", ","))
templates.env.filters["brl"] = lambda v: brl(v) if v is not None else "—"
templates.env.filters["ago"] = _fmt_ago
templates.env.filters["dt"] = _fmt_dt
templates.env.globals["csrf_token"] = get_csrf_token
templates.env.globals["app_name"] = settings.app_name
templates.env.globals["google_login"] = settings.google_login_enabled


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def nav_context(admin: AdminUser | None = None) -> dict[str, Any]:
    """Dados do menu lateral: conta em uso, bot de vendas e a lista dos bots de promoção."""
    from core import alert_service, plans, settings_service, tenancy
    from database import session_scope
    from models import Account, OfferBot
    from sales import account_config

    try:
        with session_scope() as session:
            account_id = tenancy.account_or_primary()
            account = session.get(Account, account_id)
            own = session.get(Account, admin.account_id) if admin is not None else None
            plans.expire_if_overdue(account)   # plano pago vencido vira Grátis (e guarda o aviso)
            plan = plans.for_account(account)
            nav_notice = plans.expiry_notice(account)
            nav_account = {
                "id": account_id, "name": account.name if account else "", "plan": plan.name,
                "platform_admin": bool(own and own.is_platform),
                "acting": admin is not None and account_id != admin.account_id,
                # bot de vendas: cada conta tem o seu (planos com bot de vendas, ou a conta principal)
                "sales": bool(account and (account.is_platform or plan.sales_bot)),
            }
            nav_plan = None
            if account is not None and not account.is_platform and plan.daily_posts is not None:
                from core.audit import utcnow as _now

                nav_plan = {"name": plan.name, **plans.quota(session, plan, _now(), account.id)}
            values = settings_service.get_all(session)
            bots = [
                {"id": b.id, "name": b.name, "on": b.is_active, "username": b.telegram_username}
                for b in session.scalars(select(OfferBot).order_by(OfferBot.name, OfferBot.id))
            ]
        return {
            "nav_account": nav_account,
            "nav_plan": nav_plan,
            "nav_notice": nav_notice,
            "nav_sales": {
                "username": account_config.from_values(values, account_id).bot_username if nav_account["sales"] else "",
                "online": alert_service.bot_online(values),
            },
            "nav_offers": {
                "online": alert_service.bot_online(values, key=alert_service.OFFERS_HEARTBEAT),
                "bots": bots,
            },
        }
    except Exception:  # noqa: BLE001 - o menu nunca pode derrubar a página
        return {"nav_account": None, "nav_plan": None, "nav_notice": None, "nav_sales": {"username": "", "online": False},
                "nav_offers": {"online": False, "bots": []}}


def render(request: Request, template: str, admin: AdminUser | None, **ctx: Any) -> HTMLResponse:
    flashes = request.session.pop("flash", [])
    base = {"admin": admin, "flashes": flashes, "now": utcnow()}
    if admin is not None:
        base.update(nav_context(admin))
    return templates.TemplateResponse(request, template, {**base, **ctx})


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session.setdefault("flash", []).append({"kind": kind, "message": message})


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def paginate(db: Session, stmt, page: int) -> tuple[list, dict]:
    page = max(page, 1)
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    items = db.scalars(stmt.offset((page - 1) * PER_PAGE).limit(PER_PAGE)).all()
    return list(items), {"page": page, "pages": max(ceil(total / PER_PAGE), 1), "total": total}


def slugify(value: str) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()
    return value[:100]


def parse_price(raw: str) -> Decimal:
    raw = raw.strip().replace("R$", "").replace(" ", "")
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    try:
        value = Decimal(raw).quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise ValueError("Preço inválido. Use o formato 9,90.") from exc
    if value <= 0 or value > Decimal("100000"):
        raise ValueError("O preço deve ser maior que zero e menor que 100.000.")
    return value


def parse_optional_int(raw: str, field: str, minimum: int = 1) -> int | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    if not raw.lstrip("-").isdigit() or int(raw) < minimum:
        raise ValueError(f"{field} inválido.")
    return int(raw)


def audit(db: Session, request: Request, admin: AdminUser, action: str, **details: Any) -> None:
    log_event(db, action, admin_user_id=admin.id, ip_address=client_ip(request), **details)


def valid_affiliate(url: str) -> str | None:
    url = url.strip()
    if not url:
        return ""
    if not url.startswith("https://") or len(url) > 500 or any(c.isspace() for c in url):
        return None
    return url
