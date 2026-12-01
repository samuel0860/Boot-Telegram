"""API v1 do app: bot de vendas por PIX e catálogo. Contrato em docs/API.md ("Bot de vendas e catálogo").

Espelha o painel (admin/views/sales_bot.py, catalog.py, coupons.py, sales.py e funnel.py), com as mesmas
validações e permissões:
- consultar, bloquear/desbloquear cliente e encerrar acesso: qualquer administrador da conta;
- token, pagamentos, planos, conteúdos, categorias, cupons e anonimizar cliente: só o administrador principal
  (403 `forbidden`).
Conta sem bot de vendas no plano: 403 `plan_required` (o GET /sales-bot responde com `allowed: false`).
Tudo passa pela conta da vez (core/tenancy): uma conta nunca vê nem altera os dados de outra.
Erros: {"detail": {"message": "...", "code": "..."}}; validação 422 também traz `errors` (lista de textos).
"""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from api.deps import ApiUser, api_superuser, api_user, client_ip
from api.v1 import err, iso, money
from config import settings
from core import alert_service, plans, settings_service, tenancy
from core.audit import log_event, utcnow
from core.tenancy import ALL_ACCOUNTS
from database import get_db
from models import (
    AccessLog,
    AccessType,
    Account,
    Category,
    ContentType,
    Coupon,
    OfferBot,
    Order,
    OrderStatus,
    Payment,
    PaymentStatus,
    Plan,
    Product,
    Subscription,
    SubscriptionStatus,
    User,
)


class _AppRoute(APIRoute):
    """Erros de validação do corpo/consulta no mesmo formato dos outros erros (com `code` e `errors`)."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def route(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                errors = []
                for e in exc.errors():
                    field = ".".join(str(p) for p in e.get("loc", ()) if p not in ("body", "query", "path"))
                    errors.append(f"Campo {field} inválido." if field else "Dados inválidos.")
                errors = errors or ["Dados inválidos."]
                return JSONResponse(status_code=422, content={"detail": {
                    "message": " ".join(errors), "code": "invalid_request", "errors": errors}})

        return route


router = APIRouter(prefix="/api/v1", tags=["app"], route_class=_AppRoute)

PER_PAGE = 50     # igual ao painel (admin/common.py)
STATUS_LABELS = {
    "pending": "Pendente", "paid": "Pago", "approved": "Aprovado", "active": "Ativo", "expired": "Expirado",
    "cancelled": "Cancelado", "refunded": "Estornado", "failed": "Falhou", "rejected": "Recusado",
    "revoked": "Encerrado", "charged_back": "Contestado", "one_time": "Pack único", "subscription": "Assinatura",
}
STATUS_TONES = {
    "pending": "warn", "paid": "ok", "approved": "ok", "active": "ok", "expired": "muted", "cancelled": "muted",
    "refunded": "danger", "failed": "danger", "rejected": "danger", "revoked": "danger", "charged_back": "danger",
}
CONTENT_TYPES = [   # mesmos textos do formulário do site (product_form.html)
    ("telegram_chat", "users", "Grupo ou canal do Telegram",
     "Convite individual que vale uma vez. Quem não pagou é removido.", "ID do grupo/canal, ex.: -1001234567890"),
    ("link", "link", "Link", "Um endereço na internet (Google Drive, site, área de membros).", "https://..."),
    ("file", "file", "Arquivo", "PDF, ZIP ou outro arquivo enviado pelo próprio bot.", "file_id do arquivo"),
    ("photo", "grid", "Foto", "Uma imagem enviada pelo bot.", "file_id da foto"),
    ("video", "play", "Vídeo", "Um vídeo enviado pelo bot.", "file_id do vídeo"),
    ("text", "message", "Texto", "Uma mensagem (instruções, cupom, senha de acesso).", "Texto que o cliente vai receber"),
]
CONTENT_LABELS = {"telegram_chat": "Grupo/canal do Telegram", "link": "Link", "file": "Arquivo", "photo": "Foto",
                  "video": "Vídeo", "text": "Texto"}
ACCESS_TYPES = [
    ("one_time", "Pack (pagamento único)", "A pessoa paga uma vez. Deixe a duração vazia para acesso vitalício."),
    ("subscription", "Assinatura (com validade)", "O acesso vence após os dias definidos e o bot avisa para renovar."),
]
FUNNEL_PERIODS = {"7": "7 dias", "30": "30 dias", "90": "90 dias", "all": "Tudo"}
SUB_FILTERS = {"active": "Ativas", "expired": "Vencidas", "revoked": "Encerradas", "all": "Todas"}
telegram_transport = None     # testes trocam pela resposta falsa do Telegram


# --------------------------------------------------------------------------- #
# Ajudantes
# --------------------------------------------------------------------------- #
def invalid(errors: list[str], code: str) -> HTTPException:
    return HTTPException(422, detail={"message": " ".join(errors), "code": code, "errors": errors})


def _sales_allowed(db: Session) -> bool:
    account = db.get(Account, tenancy.account_or_primary())
    return bool(account and (account.is_platform or plans.for_account(account).sales_bot))


def _require_plan(db: Session) -> None:
    if not _sales_allowed(db):
        raise err(403, "O bot de vendas faz parte do plano Pro. Veja os planos para vender pelo Telegram.",
                  "plan_required")


def sales_user(user: ApiUser = Depends(api_user), db: Session = Depends(get_db)) -> ApiUser:
    _require_plan(db)
    return user


def sales_admin(user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)) -> ApiUser:
    _require_plan(db)
    return user


def _audit(db: Session, request: Request, user: ApiUser, action: str, **details: Any) -> None:
    log_event(db, action, admin_user_id=user.admin_id, ip_address=client_ip(request), via="app", **details)


def _label(value: str) -> str:
    return STATUS_LABELS.get(value, value)


def _status(value: str) -> dict:
    return {"status": value, "status_label": _label(value), "status_tone": STATUS_TONES.get(value, "muted")}


def _options(values) -> list[dict]:
    return [{"value": v, "label": _label(v)} for v in values]


def _pager(db: Session, stmt, page: int) -> tuple[list, dict]:
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    items = db.scalars(stmt.offset((page - 1) * PER_PAGE).limit(PER_PAGE)).all()
    return list(items), {"page": page, "pages": max(-(-total // PER_PAGE), 1), "total": total, "per_page": PER_PAGE}


def _text(value: Any) -> str:
    """Campos do formulário: aceita número ou texto (o site recebe tudo como texto)."""
    if value is None or isinstance(value, bool):
        return ""
    return str(value)


def _mask(value: str, keep_prefix: bool = False) -> str | None:
    if not value:
        return None
    if keep_prefix:
        for prefix in ("APP_USR-", "TEST-"):
            if value.startswith(prefix) and len(value) > len(prefix) + 4:
                return f"{prefix}…{value[-4:]}"
    return "••••" if len(value) <= 8 else f"{value[:4]}…{value[-4:]}"


def _bot_username(db: Session) -> str:
    from sales import account_config

    return account_config.for_account(db).bot_username


def _user_ref(u: User | None) -> dict | None:
    return None if u is None else {"id": u.id, "telegram_id": u.telegram_id, "display_name": u.display_name}


def _plan_ref(p: Plan | None) -> dict | None:
    return None if p is None else {"id": p.id, "name": p.name}


def _body(model: BaseModel) -> dict:
    return model.model_dump(exclude_unset=True)


def _lock(lock: bool):
    return True if lock else None


# --------------------------------------------------------------------------- #
# Bot de vendas (página /admin/sales-bot)
# --------------------------------------------------------------------------- #
@router.get("/sales-bot")
def sales_bot(user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    from sales import account_config

    account_id = tenancy.account_or_primary()
    plan = plans.for_account(db.get(Account, account_id))
    allowed = _sales_allowed(db)
    values = settings_service.get_all(db)
    cfg = account_config.from_values(values, account_id)
    online = alert_service.bot_online(values)
    token_env = not values.get("sales_bot_token") and bool(cfg.bot_token)
    mp_env = not values.get("mp_access_token") and bool(cfg.mp_access_token)
    if online:
        bot_status, bot_hint = "online", "no ar e respondendo"
    elif cfg.bot_ready:
        bot_status, bot_hint = "starting", "ligando… (até 1 minuto)"
    else:
        bot_status, bot_hint = "missing", "cadastre o token abaixo"
    counts = {
        "plans_active": db.scalar(select(func.count(Plan.id)).where(Plan.is_active)) or 0,
        "products_active": db.scalar(select(func.count(Product.id)).where(Product.is_active)) or 0,
        "coupons_active": db.scalar(select(func.count(Coupon.id)).where(Coupon.is_active)) or 0,
    }
    return {
        "allowed": allowed,
        "can_edit": user.is_superuser,
        "plan": {"key": plan.key, "name": plan.name},
        "upgrade": None if allowed else {
            "title": "Disponível no plano Pro",
            "message": "Venda seus próprios planos e conteúdos pelo Telegram: o cliente paga no PIX e recebe o acesso "
                       "na hora, sem você fazer nada. Seu Mercado Pago, seu dinheiro direto na sua conta."},
        "online": online,
        "bot": {"connected": cfg.bot_ready, "username": cfg.bot_username or None,
                "link": f"https://t.me/{cfg.bot_username}" if cfg.bot_username else None,
                "token_masked": _mask(cfg.bot_token), "from_env": token_env,
                "can_remove": cfg.bot_ready and not token_env, "status": bot_status, "status_hint": bot_hint},
        "payments": {"provider": "mercadopago", "provider_name": "Mercado Pago", "method": "pix",
                     "connected": cfg.payments_ready,
                     "access_token_masked": _mask(cfg.mp_access_token, keep_prefix=True),
                     "test_mode": cfg.mp_access_token.startswith("TEST-"), "from_env": mp_env,
                     "webhook_ready": cfg.webhook_ready, "webhook_secret_masked": _mask(cfg.mp_webhook_secret),
                     "webhook_url": cfg.webhook_url or None},
        "support": values.get("sales_support_contact", ""),
        "tiles": [
            {"key": "bot", "label": "Bot do Telegram",
             "value": f"@{cfg.bot_username}" if cfg.bot_username else "não conectado", "hint": bot_hint,
             "tone": "green" if online else ("amber" if cfg.bot_ready else "indigo")},
            {"key": "payments", "label": "Mercado Pago",
             "value": "conectado" if cfg.payments_ready else "falta conectar",
             "hint": "o PIX cai na sua conta" if cfg.payments_ready else "sem ele o bot não gera PIX",
             "tone": "green" if cfg.payments_ready else "coral"},
            {"key": "webhook", "label": "Aviso de pagamento",
             "value": "ligado" if cfg.webhook_ready else "falta a assinatura",
             "hint": "libera o acesso na hora" if cfg.webhook_ready else "sem ele a liberação atrasa até 2 min",
             "tone": "green" if cfg.webhook_ready else "amber"},
        ],
        "catalog": counts,
    }


class TokenIn(BaseModel):
    token: str = Field(max_length=100)


@router.post("/sales-bot/token")
def sales_bot_token(body: TokenIn, request: Request, user: ApiUser = Depends(sales_admin),
                    db: Session = Depends(get_db)):
    from offers import bots as offer_bots
    from sales import account_config

    token = body.token.strip()
    try:
        me = offer_bots.telegram_get_me(token, transport=telegram_transport)
    except offer_bots.BotError as exc:
        raise invalid([str(exc)], "token_invalid") from exc
    owner = account_config.owner_of_bot_id(db, me.id)
    in_offers = db.scalar(select(OfferBot.id).where(OfferBot.telegram_id == me.id),
                          execution_options={ALL_ACCOUNTS: True})
    if (owner and owner != tenancy.account_or_primary()) or in_offers:
        raise err(409, "Esse bot do Telegram já está em uso (como bot de ofertas ou em outra conta). "
                       "Crie um bot novo no @BotFather só para vendas.", "token_in_use")
    settings_service.set_values(db, {"sales_bot_token": token, "sales_bot_id": str(me.id),
                                     "sales_bot_username": me.username}, user.admin_id)
    _audit(db, request, user, "sales_bot_token_set", bot=me.username)
    db.commit()
    return {"message": f"Bot @{me.username} conectado. Ele entra no ar em até 1 minuto.",
            "sales_bot": sales_bot(user, db)}


@router.delete("/sales-bot/token")
def sales_bot_token_remove(request: Request, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    settings_service.set_values(db, {"sales_bot_token": "", "sales_bot_id": "", "sales_bot_username": ""},
                                user.admin_id)
    _audit(db, request, user, "sales_bot_token_removed")
    db.commit()
    return {"message": "Token removido: o bot de vendas desliga em até 1 minuto.", "sales_bot": sales_bot(user, db)}


class PaymentsIn(BaseModel):
    mp_access_token: str = Field("", max_length=200)
    mp_webhook_secret: str = Field("", max_length=200)
    support: str = Field("", max_length=120)


@router.put("/sales-bot/payments")
def sales_bot_payments(body: PaymentsIn, request: Request, user: ApiUser = Depends(sales_admin),
                       db: Session = Depends(get_db)):
    """Token e assinatura vazios mantêm o valor atual, como no site. `support` ausente também mantém."""
    updates: dict[str, str] = {}
    if "support" in _body(body):
        updates["sales_support_contact"] = body.support.strip()
    token = body.mp_access_token.strip()
    if token:
        if not token.startswith(("APP_USR-", "TEST-")):
            raise invalid(["O Access Token do Mercado Pago começa com APP_USR- (produção) ou TEST- (teste)."],
                          "payments_invalid")
        updates["mp_access_token"] = token
    secret = body.mp_webhook_secret.strip()
    if secret:
        updates["mp_webhook_secret"] = secret
    if updates:
        settings_service.set_values(db, updates, user.admin_id)
    _audit(db, request, user, "sales_payments_saved", token=bool(token), secret=bool(secret))
    db.commit()
    return {"message": "Dados de pagamento salvos.", "sales_bot": sales_bot(user, db)}


# --------------------------------------------------------------------------- #
# Conteúdos (produtos)
# --------------------------------------------------------------------------- #
def _product_out(p: Product, full: bool = False) -> dict:
    out = {
        "id": p.id, "name": p.name, "slug": p.slug, "description": p.description,
        "category": {"id": p.category.id, "name": p.category.name} if p.category else None,
        "content_type": p.content_type.value, "content_type_label": CONTENT_LABELS.get(p.content_type.value),
        "sort_order": p.sort_order, "is_active": p.is_active,
        "plans": [{"id": pl.id, "name": pl.name, "is_active": pl.is_active} for pl in p.plans],
        "created_at": iso(p.created_at), "updated_at": iso(p.updated_at),
    }
    if full:
        out["content_value"] = p.content_value
    return out


def _product(db: Session, product_id: int, lock: bool = False) -> Product:
    stmt = (select(Product).options(selectinload(Product.category), selectinload(Product.plans))
            .where(Product.id == product_id))
    product = db.scalar(stmt.with_for_update(of=Product) if lock else stmt)
    if product is None:
        raise err(404, "Conteúdo não encontrado.", "not_found")
    return product


def _categories(db: Session) -> list[Category]:
    return list(db.scalars(select(Category).order_by(Category.sort_order, Category.name)).all())


@router.get("/products")
def products(user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Product).options(selectinload(Product.category), selectinload(Product.plans))
                      .order_by(Product.category_id.nulls_last(), Product.sort_order, Product.id)).all()
    return {"can_edit": user.is_superuser, "items": [_product_out(p) for p in rows]}


@router.get("/products/form")
def product_form(user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    return {
        "content_types": [{"value": v, "icon": ic, "label": t, "description": d, "placeholder": ph}
                          for v, ic, t, d, ph in CONTENT_TYPES],
        "categories": [{"id": c.id, "name": c.name, "is_active": c.is_active} for c in _categories(db)],
        "defaults": {"name": "", "slug": "", "description": "", "category_id": None, "content_type": "text",
                     "content_value": "", "sort_order": 0, "is_active": True},
        "limits": {"name": 150, "slug": 100, "description": 2000, "content_value": 4000},
    }


@router.get("/products/{product_id}")
def product_detail(product_id: int, user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    """`content_value` (o conteúdo privado) só vem para o administrador principal, como no site."""
    return {"can_edit": user.is_superuser, "product": _product_out(_product(db, product_id), full=user.is_superuser)}


class ProductIn(BaseModel):
    name: str = Field("", max_length=150)
    slug: str = Field("", max_length=100)
    description: str | None = Field("", max_length=2000)
    category_id: int | None = None
    content_type: str = Field("text", max_length=32)
    content_value: str = Field("", max_length=4000)
    sort_order: int | str | None = 0
    is_active: bool = True


def _save_product(db: Session, request: Request, user: ApiUser, product: Product | None, data: dict) -> Product:
    from admin.common import SLUG_RE, parse_optional_int, slugify
    from admin.views.catalog import _validate_content

    is_new = product is None
    current = {} if is_new else {
        "name": product.name, "slug": product.slug, "description": product.description or "",
        "category_id": product.category_id, "content_type": product.content_type.value,
        "content_value": product.content_value, "sort_order": product.sort_order, "is_active": product.is_active}
    form = {**ProductIn().model_dump(), **current, **data}
    name = _text(form["name"]).strip()
    try:
        if not name:
            raise ValueError("Informe o nome.")
        final_slug = (_text(form["slug"]).strip() or slugify(name)).lower()
        if not SLUG_RE.match(final_slug):
            raise ValueError("Slug inválido.")
        if form["content_type"] not in CONTENT_LABELS:
            raise ValueError("Tipo de conteúdo inválido.")
        ctype = ContentType(form["content_type"])
        category_id = form["category_id"]
        if category_id is not None and db.get(Category, category_id) is None:
            raise ValueError("Categoria inválida.")
        content = _validate_content(ctype, _text(form["content_value"]))
        sort_order = parse_optional_int(_text(form["sort_order"]), "Ordem", minimum=0) or 0
    except ValueError as exc:
        raise invalid([str(exc)], "product_invalid") from exc
    if is_new:
        product = Product()
        db.add(product)
    product.name = name
    product.slug = final_slug
    product.description = _text(form["description"]).strip() or None
    product.category_id = category_id
    product.content_type = ctype
    product.content_value = content
    product.sort_order = sort_order
    product.is_active = bool(form["is_active"])
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise invalid(["Já existe um conteúdo com este slug."], "product_invalid") from exc
    _audit(db, request, user, "product_saved", product_id=product.id, created=is_new)
    db.commit()
    return product


@router.post("/products", status_code=201)
def product_create(body: ProductIn, request: Request, user: ApiUser = Depends(sales_admin),
                   db: Session = Depends(get_db)):
    product = _save_product(db, request, user, None, _body(body))
    return {"product": _product_out(_product(db, product.id), full=True)}


@router.put("/products/{product_id}")
def product_update(product_id: int, body: ProductIn, request: Request, user: ApiUser = Depends(sales_admin),
                   db: Session = Depends(get_db)):
    """Só os campos enviados mudam; os outros ficam como estão."""
    product = _save_product(db, request, user, _product(db, product_id, lock=True), _body(body))
    return {"product": _product_out(_product(db, product.id), full=True)}


@router.post("/products/{product_id}/toggle")
def product_toggle(product_id: int, request: Request, user: ApiUser = Depends(sales_admin),
                   db: Session = Depends(get_db)):
    product = _product(db, product_id, lock=True)
    product.is_active = not product.is_active
    _audit(db, request, user, "product_toggled", product_id=product.id, is_active=product.is_active)
    db.commit()
    return {"id": product.id, "is_active": product.is_active}


# --------------------------------------------------------------------------- #
# Planos do bot (o que o cliente compra)
# --------------------------------------------------------------------------- #
def _sold(db: Session) -> dict[int, int]:
    return dict(db.execute(select(Order.plan_id, func.count(Order.id)).where(Order.status == OrderStatus.PAID)
                           .group_by(Order.plan_id)).all())


def _plan_out(p: Plan, sold: dict[int, int]) -> dict:
    return {
        "id": p.id, "name": p.name, "slug": p.slug, "description": p.description, "price": money(p.price),
        "currency": p.currency, "access_type": p.access_type.value, "access_type_label": _label(p.access_type.value),
        "duration_days": p.duration_days, "duration_label": p.duration_label, "sort_order": p.sort_order,
        "is_active": p.is_active, "sold": sold.get(p.id, 0),
        "products": [{"id": x.id, "name": x.name, "is_active": x.is_active} for x in p.products],
        "created_at": iso(p.created_at), "updated_at": iso(p.updated_at),
    }


def _bot_plan(db: Session, plan_id: int, lock: bool = False) -> Plan:
    stmt = select(Plan).options(selectinload(Plan.products)).where(Plan.id == plan_id)
    plan = db.scalar(stmt.with_for_update(of=Plan) if lock else stmt)
    if plan is None:
        raise err(404, "Plano não encontrado.", "not_found")
    return plan


@router.get("/sales-plans")
def sales_plans(user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Plan).options(selectinload(Plan.products)).order_by(Plan.sort_order, Plan.id)).all()
    sold = _sold(db)
    return {"can_edit": user.is_superuser, "items": [_plan_out(p, sold) for p in rows],
            "note": "Planos não são apagados, para preservar o histórico de vendas: use Ocultar. "
                    "Mudar o preço não altera pedidos já feitos."}


@router.get("/sales-plans/form")
def sales_plan_form(user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Product).options(selectinload(Product.category))
                      .order_by(Product.sort_order, Product.id)).all()
    return {
        "access_types": [{"value": v, "label": t, "description": d} for v, t, d in ACCESS_TYPES],
        "products": [{"id": p.id, "name": p.name, "is_active": p.is_active,
                      "category": p.category.name if p.category else None} for p in rows],
        "defaults": {"name": "", "slug": "", "description": "", "price": "", "access_type": "subscription",
                     "duration_days": 30, "sort_order": 0, "is_active": True, "product_ids": []},
        "limits": {"name": 100, "slug": 100, "description": 2000, "price_max": "100000.00"},
    }


@router.get("/sales-plans/{plan_id}")
def sales_plan_detail(plan_id: int, user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    return {"can_edit": user.is_superuser, "plan": _plan_out(_bot_plan(db, plan_id), _sold(db))}


class PlanIn(BaseModel):
    name: str = Field("", max_length=100)
    slug: str = Field("", max_length=100)
    description: str | None = Field("", max_length=2000)
    price: str | int | float = Field("", description='Texto "14.30" (ou "14,30")')
    access_type: str = Field("subscription", max_length=32)
    duration_days: int | str | None = None
    sort_order: int | str | None = 0
    is_active: bool = True
    product_ids: list[int] = Field(default_factory=list, max_length=500)


def _save_plan(db: Session, request: Request, user: ApiUser, plan: Plan | None, data: dict) -> Plan:
    from admin.views.catalog import _apply_plan_form

    is_new = plan is None
    current = {} if is_new else {
        "name": plan.name, "slug": plan.slug, "description": plan.description or "", "price": str(plan.price),
        "access_type": plan.access_type.value, "duration_days": plan.duration_days, "sort_order": plan.sort_order,
        "is_active": plan.is_active, "product_ids": [p.id for p in plan.products]}
    merged = {**PlanIn().model_dump(), **current, **data}
    form = {k: _text(merged[k]) for k in ("name", "slug", "description", "price", "access_type", "duration_days",
                                          "sort_order")}
    form["is_active"] = bool(merged["is_active"])
    form["product_ids"] = list(merged["product_ids"])
    if form["access_type"] not in {a.value for a in AccessType}:
        raise invalid(["Tipo de acesso inválido."], "plan_invalid")
    old_price = None if is_new else plan.price
    target = Plan() if is_new else plan
    try:
        _apply_plan_form(db, target, form)
        if is_new:
            db.add(target)
        db.flush()
    except ValueError as exc:
        db.rollback()
        raise invalid([str(exc)], "plan_invalid") from exc
    except IntegrityError as exc:
        db.rollback()
        raise invalid(["Já existe um plano com este slug."], "plan_invalid") from exc
    _audit(db, request, user, "plan_created" if is_new else "plan_updated", plan_id=target.id, slug=target.slug,
           price=str(target.price), old_price=str(old_price) if old_price is not None else None)
    db.commit()
    return target


@router.post("/sales-plans", status_code=201)
def sales_plan_create(body: PlanIn, request: Request, user: ApiUser = Depends(sales_admin),
                      db: Session = Depends(get_db)):
    plan = _save_plan(db, request, user, None, _body(body))
    return {"plan": _plan_out(_bot_plan(db, plan.id), _sold(db))}


@router.put("/sales-plans/{plan_id}")
def sales_plan_update(plan_id: int, body: PlanIn, request: Request, user: ApiUser = Depends(sales_admin),
                      db: Session = Depends(get_db)):
    """Só os campos enviados mudam. `product_ids` enviado substitui a lista inteira."""
    plan = _save_plan(db, request, user, _bot_plan(db, plan_id, lock=True), _body(body))
    return {"plan": _plan_out(_bot_plan(db, plan.id), _sold(db))}


@router.post("/sales-plans/{plan_id}/toggle")
def sales_plan_toggle(plan_id: int, request: Request, user: ApiUser = Depends(sales_admin),
                      db: Session = Depends(get_db)):
    plan = _bot_plan(db, plan_id, lock=True)
    plan.is_active = not plan.is_active
    _audit(db, request, user, "plan_toggled", plan_id=plan.id, is_active=plan.is_active)
    db.commit()
    return {"id": plan.id, "is_active": plan.is_active}


# --------------------------------------------------------------------------- #
# Categorias
# --------------------------------------------------------------------------- #
def _category_out(c: Category, counts: dict) -> dict:
    return {"id": c.id, "name": c.name, "slug": c.slug, "description": c.description, "sort_order": c.sort_order,
            "is_active": c.is_active, "products_count": counts.get(c.id, 0)}


def _category_counts(db: Session) -> dict:
    return dict(db.execute(select(Product.category_id, func.count(Product.id)).group_by(Product.category_id)).all())


def _category(db: Session, category_id: int, lock: bool = False) -> Category:
    category = db.get(Category, category_id, with_for_update=_lock(lock))
    if category is None:
        raise err(404, "Categoria não encontrada.", "not_found")
    return category


@router.get("/categories")
def categories(user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    counts = _category_counts(db)
    return {"can_edit": user.is_superuser, "items": [_category_out(c, counts) for c in _categories(db)]}


@router.get("/categories/{category_id}")
def category_detail(category_id: int, user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    return {"can_edit": user.is_superuser, "category": _category_out(_category(db, category_id), _category_counts(db))}


class CategoryIn(BaseModel):
    name: str = Field("", max_length=100)
    description: str | None = Field("", max_length=1000)
    sort_order: int | str | None = 0


def _save_category(db: Session, request: Request, user: ApiUser, category: Category | None, data: dict) -> Category:
    from admin.common import parse_optional_int, slugify

    merged = {**CategoryIn().model_dump(),
              **({} if category is None else {"name": category.name, "description": category.description or "",
                                              "sort_order": category.sort_order}), **data}
    name = _text(merged["name"]).strip()
    if not name:
        raise invalid(["Informe o nome da categoria."], "category_invalid")
    try:
        sort_order = parse_optional_int(_text(merged["sort_order"]), "Ordem", minimum=0) or 0
    except ValueError as exc:
        raise invalid([str(exc)], "category_invalid") from exc
    is_new = category is None
    if is_new:
        category = Category(slug=slugify(name) or "categoria")
        db.add(category)
    category.name = name
    category.description = _text(merged["description"]).strip() or None
    category.sort_order = sort_order
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise invalid(["Já existe uma categoria com esse nome."], "category_invalid") from exc
    _audit(db, request, user, "category_saved", category_id=category.id)
    db.commit()
    return category


@router.post("/categories", status_code=201)
def category_create(body: CategoryIn, request: Request, user: ApiUser = Depends(sales_admin),
                    db: Session = Depends(get_db)):
    category = _save_category(db, request, user, None, _body(body))
    return {"category": _category_out(category, _category_counts(db))}


@router.put("/categories/{category_id}")
def category_update(category_id: int, body: CategoryIn, request: Request, user: ApiUser = Depends(sales_admin),
                    db: Session = Depends(get_db)):
    category = _save_category(db, request, user, _category(db, category_id, lock=True), _body(body))
    return {"category": _category_out(category, _category_counts(db))}


@router.post("/categories/{category_id}/toggle")
def category_toggle(category_id: int, request: Request, user: ApiUser = Depends(sales_admin),
                    db: Session = Depends(get_db)):
    category = _category(db, category_id, lock=True)
    category.is_active = not category.is_active
    _audit(db, request, user, "category_toggled", category_id=category.id, is_active=category.is_active)
    db.commit()
    return {"id": category.id, "is_active": category.is_active}


# --------------------------------------------------------------------------- #
# Cupons
# --------------------------------------------------------------------------- #
def _coupon_stats(db: Session) -> tuple[dict, dict]:
    paid = (Order.coupon_id.is_not(None), Order.status == OrderStatus.PAID)
    uses = dict(db.execute(select(Order.coupon_id, func.count(Order.id)).where(*paid).group_by(Order.coupon_id)).all())
    revenue = dict(db.execute(select(Order.coupon_id, func.coalesce(func.sum(Order.amount), 0)).where(*paid)
                              .group_by(Order.coupon_id)).all())
    return uses, revenue


def _start() -> str:
    return settings.telegram_start_param or "bot"


def _coupon_out(c: Coupon, uses: dict, revenue: dict, bot_username: str) -> dict:
    from admin.common import TZ

    return {
        "id": c.id, "code": c.code, "percent_off": c.percent_off, "plan": _plan_ref(c.plan),
        "max_uses": c.max_uses, "uses": uses.get(c.id, 0), "revenue": money(revenue.get(c.id, 0)),
        "valid_until": iso(c.valid_until),
        "valid_until_day": c.valid_until.astimezone(TZ).date().isoformat() if c.valid_until else None,
        "is_active": c.is_active, "created_at": iso(c.created_at),
        "link": f"https://t.me/{bot_username}?start={_start()}__{c.code}" if bot_username else None,
    }


def _coupon(db: Session, coupon_id: int, lock: bool = False) -> Coupon:
    stmt = select(Coupon).options(selectinload(Coupon.plan)).where(Coupon.id == coupon_id)
    coupon = db.scalar(stmt.with_for_update(of=Coupon) if lock else stmt)
    if coupon is None:
        raise err(404, "Cupom não encontrado.", "not_found")
    return coupon


@router.get("/coupons")
def coupons(user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Coupon).options(selectinload(Coupon.plan))
                      .order_by(Coupon.is_active.desc(), Coupon.id.desc())).all()
    uses, revenue = _coupon_stats(db)
    bot = _bot_username(db)
    return {"can_edit": user.is_superuser, "items": [_coupon_out(c, uses, revenue, bot) for c in rows],
            "bot_username": bot or None, "link_template": f"https://t.me/{bot or 'SeuBot'}?start={_start()}__CODIGO"}


@router.get("/coupons/form")
def coupon_form(user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(Plan).order_by(Plan.sort_order, Plan.price)).all()
    return {"plans": [{"id": p.id, "name": p.name, "price": money(p.price), "is_active": p.is_active} for p in rows],
            "rules": {"code_pattern": "^[A-Za-z0-9_-]{3,32}$", "percent_min": 1, "percent_max": 90,
                      "max_uses_max": 9999999},
            "defaults": {"code": "", "percent_off": None, "plan_id": None, "max_uses": None, "valid_until": None}}


@router.get("/coupons/{coupon_id}")
def coupon_detail(coupon_id: int, user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    uses, revenue = _coupon_stats(db)
    return {"can_edit": user.is_superuser,
            "coupon": _coupon_out(_coupon(db, coupon_id), uses, revenue, _bot_username(db))}


class CouponIn(BaseModel):
    code: str = Field(max_length=32)
    percent_off: int | str = Field(description="1 a 90")
    plan_id: int | None = None
    max_uses: int | str | None = None
    valid_until: str | None = Field(None, max_length=10, description="AAAA-MM-DD (vale até 23:59 desse dia)")


@router.post("/coupons", status_code=201)
def coupon_create(body: CouponIn, request: Request, user: ApiUser = Depends(sales_admin),
                  db: Session = Depends(get_db)):
    from admin.common import TZ
    from sales import sales_service

    code = sales_service.normalize_code(body.code)
    errors = []
    if not sales_service.CODE_RE.match(code):
        errors.append("Código inválido: use de 3 a 32 letras, números, - ou _ (sem espaços).")
    raw_pct = _text(body.percent_off).strip()
    pct = int(raw_pct) if raw_pct.isdigit() else 0
    if not 1 <= pct <= 90:
        errors.append("O desconto deve ser de 1% a 90%.")
    plan = db.get(Plan, body.plan_id) if body.plan_id is not None else None
    if body.plan_id is not None and plan is None:
        errors.append("Plano inválido.")
    raw_uses = _text(body.max_uses).strip()
    uses = int(raw_uses) if raw_uses.isdigit() and 0 < int(raw_uses) <= 9999999 else None
    until = None
    if (body.valid_until or "").strip():
        try:
            day = datetime.strptime(body.valid_until.strip(), "%Y-%m-%d").date()
            until = datetime.combine(day, time(23, 59, 59), tzinfo=TZ)
        except ValueError:
            errors.append("Data de validade inválida.")
    if sales_service.CODE_RE.match(code) and db.scalar(select(Coupon.id).where(Coupon.code == code)):
        errors.append(f"Já existe um cupom {code}.")
    if errors:
        raise invalid(errors, "coupon_invalid")
    coupon = Coupon(code=code, percent_off=pct, plan_id=plan.id if plan else None, max_uses=uses, valid_until=until)
    db.add(coupon)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise invalid([f"Já existe um cupom {code}."], "coupon_invalid") from exc
    _audit(db, request, user, "coupon_created", code=code, percent_off=pct, plan_id=plan.id if plan else None)
    db.commit()
    uses_map, revenue = _coupon_stats(db)
    return {"message": f"Cupom {code} criado: {pct}% de desconto.",
            "coupon": _coupon_out(_coupon(db, coupon.id), uses_map, revenue, _bot_username(db))}


@router.post("/coupons/{coupon_id}/toggle")
def coupon_toggle(coupon_id: int, request: Request, user: ApiUser = Depends(sales_admin),
                  db: Session = Depends(get_db)):
    coupon = _coupon(db, coupon_id, lock=True)
    coupon.is_active = not coupon.is_active
    _audit(db, request, user, "coupon_toggled", code=coupon.code, active=coupon.is_active)
    db.commit()
    return {"id": coupon.id, "is_active": coupon.is_active,
            "message": f"Cupom {coupon.code} {'ativado' if coupon.is_active else 'desativado'}."}


# --------------------------------------------------------------------------- #
# Pedidos e pagamentos (transações)
# --------------------------------------------------------------------------- #
def _payment_out(p: Payment, with_order: bool = True) -> dict:
    out = {
        "id": p.id, "order_id": p.order_id, "provider": p.provider, "provider_payment_id": p.provider_payment_id,
        "method": p.method, "amount": money(p.amount), "currency": p.currency, **_status(p.status.value),
        "status_detail": p.status_detail, "validation_error": p.validation_error,
        "created_at": iso(p.created_at), "approved_at": iso(p.approved_at), "expires_at": iso(p.expires_at),
    }
    if with_order:
        out["user"] = _user_ref(p.order.user)
        out["plan"] = _plan_ref(p.order.plan)
    return out


def _subscription_out(s: Subscription, with_user: bool = True) -> dict:
    out = {
        "id": s.id, "plan": _plan_ref(s.plan), "order_id": s.order_id, **_status(s.status.value),
        "starts_at": iso(s.starts_at), "expires_at": iso(s.expires_at), "lifetime": s.expires_at is None,
        "revoked_at": iso(s.revoked_at), "revoke_reason": s.revoke_reason,
        "access_removed_at": iso(s.access_removed_at), "can_revoke": s.status == SubscriptionStatus.ACTIVE,
    }
    if with_user:
        out["user"] = _user_ref(s.user)
    return out


def _order_out(o: Order, with_user: bool = True) -> dict:
    if o.delivered_at:
        delivery = "delivered"
    elif o.status == OrderStatus.PAID:
        delivery = "waiting"
    else:
        delivery = None
    out = {
        "id": o.id, "public_id": str(o.public_id), "code": str(o.public_id)[:8], "plan": _plan_ref(o.plan),
        "amount": money(o.amount), "currency": o.currency, **_status(o.status.value),
        "coupon": {"id": o.coupon.id, "code": o.coupon.code, "percent_off": o.coupon.percent_off} if o.coupon else None,
        "created_at": iso(o.created_at), "expires_at": iso(o.expires_at), "paid_at": iso(o.paid_at),
        "delivered_at": iso(o.delivered_at), "delivery": delivery, "delivery_attempts": o.delivery_attempts,
        "delivery_error": o.delivery_error,
    }
    if with_user:
        out["user"] = _user_ref(o.user)
    return out


@router.get("/orders")
def orders(status: str = Query("", max_length=32), page: int = Query(1, ge=1, le=100000),
           user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    """`status` vazio (ou desconhecido) = todos, como no site."""
    stmt = (select(Order).options(selectinload(Order.user), selectinload(Order.plan), selectinload(Order.coupon))
            .order_by(Order.id.desc()))
    if status in {s.value for s in OrderStatus}:
        stmt = stmt.where(Order.status == OrderStatus(status))
    else:
        status = ""
    rows, pager = _pager(db, stmt, page)
    return {"status": status, "statuses": _options(s.value for s in OrderStatus), **pager,
            "items": [_order_out(o) for o in rows]}


@router.get("/orders/{order_id}")
def order_detail(order_id: int, user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    order = db.scalar(select(Order).where(Order.id == order_id).options(
        selectinload(Order.user), selectinload(Order.plan), selectinload(Order.coupon),
        selectinload(Order.payments), selectinload(Order.subscription).selectinload(Subscription.plan)))
    if order is None:
        raise err(404, "Pedido não encontrado.", "not_found")
    return {"order": {**_order_out(order),
                      "payments": [_payment_out(p, with_order=False) for p in order.payments],
                      "subscription": _subscription_out(order.subscription, with_user=False)
                      if order.subscription else None}}


@router.get("/payments")
def payments(status: str = Query("", max_length=32), page: int = Query(1, ge=1, le=100000),
             user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    stmt = (select(Payment)
            .options(selectinload(Payment.order).selectinload(Order.user),
                     selectinload(Payment.order).selectinload(Order.plan))
            .order_by(Payment.id.desc()))
    if status in {s.value for s in PaymentStatus}:
        stmt = stmt.where(Payment.status == PaymentStatus(status))
    else:
        status = ""
    rows, pager = _pager(db, stmt, page)
    return {"status": status, "statuses": _options(s.value for s in PaymentStatus), **pager,
            "items": [_payment_out(p) for p in rows]}


@router.get("/payments/{payment_id}")
def payment_detail(payment_id: int, user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    payment = db.scalar(select(Payment).where(Payment.id == payment_id).options(
        selectinload(Payment.order).selectinload(Order.user), selectinload(Payment.order).selectinload(Order.plan)))
    if payment is None:
        raise err(404, "Pagamento não encontrado.", "not_found")
    return {"payment": {**_payment_out(payment), "pix_qr_code": payment.pix_qr_code,
                        "pix_ticket_url": payment.pix_ticket_url}}


# --------------------------------------------------------------------------- #
# Assinaturas (acessos)
# --------------------------------------------------------------------------- #
@router.get("/subscriptions")
def subscriptions(status: Literal["active", "expired", "revoked", "all"] = "active",
                  page: int = Query(1, ge=1, le=100000), user: ApiUser = Depends(sales_user),
                  db: Session = Depends(get_db)):
    now = utcnow()
    stmt = select(Subscription).options(selectinload(Subscription.user), selectinload(Subscription.plan))
    if status == "active":
        stmt = stmt.where(Subscription.status == SubscriptionStatus.ACTIVE,
                          or_(Subscription.expires_at.is_(None), Subscription.expires_at > now)
                          ).order_by(Subscription.expires_at.asc().nulls_last())
    elif status == "expired":
        stmt = stmt.where(or_(Subscription.status == SubscriptionStatus.EXPIRED,
                              (Subscription.status == SubscriptionStatus.ACTIVE) & (Subscription.expires_at <= now))
                          ).order_by(Subscription.expires_at.desc())
    elif status == "revoked":
        stmt = stmt.where(Subscription.status == SubscriptionStatus.REVOKED).order_by(Subscription.revoked_at.desc())
    else:
        stmt = stmt.order_by(Subscription.id.desc())
    rows, pager = _pager(db, stmt, page)
    return {"status": status, "statuses": [{"value": k, "label": v} for k, v in SUB_FILTERS.items()], **pager,
            "items": [_subscription_out(s) for s in rows]}


class RevokeIn(BaseModel):
    reason: str = Field("", max_length=200)


@router.post("/subscriptions/{sub_id}/revoke")
def subscription_revoke(sub_id: int, request: Request, body: RevokeIn | None = None,
                        user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    """Encerra o acesso (qualquer administrador, como no site). O bot remove a pessoa dos grupos/canais."""
    from sales.access_service import revoke_subscription

    sub = db.get(Subscription, sub_id, with_for_update=True)
    if sub is None:
        raise err(404, "Acesso não encontrado.", "not_found")
    reason = (body.reason if body else "").strip() or "encerrado pelo administrador"
    if not revoke_subscription(db, sub, reason, admin_user_id=user.admin_id, ip=client_ip(request), via="app"):
        raise err(409, "Este acesso já estava encerrado.", "already_revoked")
    db.commit()
    sub = db.scalar(select(Subscription).where(Subscription.id == sub_id)
                    .options(selectinload(Subscription.user), selectinload(Subscription.plan)))
    return {"message": "Acesso encerrado. O bot removerá o usuário dos grupos/canais em instantes.",
            "subscription": _subscription_out(sub)}


# --------------------------------------------------------------------------- #
# Clientes (pessoas que iniciaram o bot de vendas)
# --------------------------------------------------------------------------- #
def _customer_out(u: User) -> dict:
    return {"id": u.id, "telegram_id": u.telegram_id, "username": u.username, "first_name": u.first_name,
            "last_name": u.last_name, "display_name": u.display_name, "language_code": u.language_code,
            "source": u.source, "is_blocked": u.is_blocked, "created_at": iso(u.created_at),
            "last_seen_at": iso(u.last_seen_at)}


def _customer(db: Session, user_id: int, lock: bool = False) -> User:
    customer = db.get(User, user_id, with_for_update=_lock(lock))
    if customer is None:
        raise err(404, "Cliente não encontrado.", "not_found")
    return customer


@router.get("/customers")
def customers(q: str = Query("", max_length=100), active: bool = False, page: int = Query(1, ge=1, le=100000),
              user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    """`q`: nome, @username ou Telegram ID. `active=true`: só quem usou o bot nos últimos 7 dias."""
    since = utcnow() - timedelta(days=7)
    stmt = select(User).order_by(User.id.desc())
    if active:
        stmt = select(User).where(User.last_seen_at >= since).order_by(User.last_seen_at.desc())
    q = q.strip()
    if q:
        like = f"%{q.lstrip('@')}%"
        conds = [User.username.ilike(like), User.first_name.ilike(like), User.last_name.ilike(like)]
        if q.lstrip("-").isdigit():
            conds.append(User.telegram_id == int(q))
        stmt = stmt.where(or_(*conds))
    rows, pager = _pager(db, stmt, page)
    active_7d = db.scalar(select(func.count(User.id)).where(User.last_seen_at >= since)) or 0
    return {"q": q, "active": active, "active_7d": active_7d, "can_anonymize": user.is_superuser, **pager,
            "items": [_customer_out(u) for u in rows]}


@router.get("/customers/{user_id}")
def customer_detail(user_id: int, user: ApiUser = Depends(sales_user), db: Session = Depends(get_db)):
    customer = _customer(db, user_id)
    order_rows = db.scalars(select(Order).where(Order.user_id == customer.id)
                            .options(selectinload(Order.plan), selectinload(Order.payments), selectinload(Order.coupon))
                            .order_by(Order.id.desc())).all()
    subs = db.scalars(select(Subscription).where(Subscription.user_id == customer.id)
                      .options(selectinload(Subscription.plan)).order_by(Subscription.id.desc())).all()
    logs = db.scalars(select(AccessLog).where(AccessLog.user_id == customer.id)
                      .order_by(AccessLog.id.desc()).limit(100)).all()
    return {
        "customer": _customer_out(customer),
        "can_anonymize": user.is_superuser,
        "subscriptions": [_subscription_out(s, with_user=False) for s in subs],
        "orders": [{**_order_out(o, with_user=False),
                    "payments": [_payment_out(p, with_order=False) for p in o.payments]} for o in order_rows],
        "history": [{"created_at": iso(entry.created_at), "action": entry.action, "details": entry.details}
                    for entry in logs],
    }


class BlockIn(BaseModel):
    blocked: bool


@router.post("/customers/{user_id}/block")
def customer_block(user_id: int, body: BlockIn, request: Request, user: ApiUser = Depends(sales_user),
                   db: Session = Depends(get_db)):
    """Bloqueia (`blocked: true`) ou desbloqueia (qualquer administrador, como no site)."""
    customer = _customer(db, user_id, lock=True)
    customer.is_blocked = body.blocked
    log_event(db, "user_blocked" if customer.is_blocked else "user_unblocked", user_id=customer.id,
              admin_user_id=user.admin_id, ip_address=client_ip(request), via="app")
    db.commit()
    return {"message": "Usuário bloqueado." if customer.is_blocked else "Usuário desbloqueado.",
            "customer": _customer_out(customer)}


@router.post("/customers/{user_id}/anonymize")
def customer_anonymize(user_id: int, request: Request, user: ApiUser = Depends(sales_admin),
                       db: Session = Depends(get_db)):
    """LGPD: apaga nome, @usuário e histórico de ações. Pedidos e pagamentos ficam. Não dá para desfazer."""
    from core import retention_service

    _customer(db, user_id)
    db.rollback()
    if not retention_service.anonymize_user(user_id, user.admin_id, client_ip(request), via="app"):
        raise err(404, "Cliente não encontrado.", "not_found")
    return {"message": "Dados pessoais do cliente apagados. Pedidos e pagamentos foram mantidos.",
            "customer": _customer_out(_customer(db, user_id))}


# --------------------------------------------------------------------------- #
# Funil por origem
# --------------------------------------------------------------------------- #
@router.get("/sales-funnel")
def sales_funnel(period: Literal["7", "30", "90", "all"] = "30", user: ApiUser = Depends(sales_user),
                 db: Session = Depends(get_db)):
    from sales import sales_service

    since = None if period == "all" else utcnow() - timedelta(days=int(period))
    rows = sales_service.funnel_by_source(db, since)
    total = sales_service.FunnelRow(
        source="Total", users=sum(r.users for r in rows), checkout_users=sum(r.checkout_users for r in rows),
        buyers=sum(r.buyers for r in rows), orders_paid=sum(r.orders_paid for r in rows),
        revenue=sum((r.revenue for r in rows), Decimal("0")))

    def out(r) -> dict:
        return {"source": r.source, "users": r.users, "checkout_users": r.checkout_users,
                "checkout_rate": f"{r.checkout_rate:.1f}", "buyers": r.buyers, "conversion": f"{r.conversion:.1f}",
                "orders_paid": r.orders_paid, "revenue": money(r.revenue), "ticket": money(r.ticket)}

    bot = _bot_username(db)
    examples = (("Bio do TikTok", "tiktok-bio"), ("Vídeo específico", "tiktok-v12"), ("Instagram", "insta"),
                ("Com cupom", "tiktok__PROMO10"))
    return {"period": period, "periods": [{"value": k, "label": v} for k, v in FUNNEL_PERIODS.items()],
            "rows": [out(r) for r in rows], "total": out(total), "bot_username": bot or None,
            "link_examples": [{"label": label, "link": f"https://t.me/{bot or 'SeuBot'}?start={start}"}
                              for label, start in examples]}
