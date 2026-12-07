"""API v1 do app: login (senha, Google ou Apple), painel, financeiro, bots e ofertas.

Respostas em JSON. Valores em dinheiro vão como texto com ponto ("14.30") para não perder centavos;
datas em ISO 8601 (UTC). Erros: {"detail": {"message": "...", "code": "..."}}.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from admin import totp
from admin.auth import (
    apple_admin,
    authenticate,
    complete_login,
    google_admin,
    ip_blocked,
    register_failure,
    twofa_blocked,
)
from api.deps import ApiUser, api_superuser, api_user, api_user_any, client_ip, unauthorized
from config import settings
from core import (
    alert_service,
    api_tokens,
    app_config,
    apple_auth,
    google_auth,
    lgpd,
    push,
    settings_service,
    tenancy,
    web_login,
)
from core.audit import log_event, utcnow
from core.tenancy import ALL_ACCOUNTS
from database import get_db
from models import (
    AccessLog,
    Account,
    AdminUser,
    OfferBot,
    OfferPost,
    OfferStatus,
    Order,
    OrderStatus,
    PromoOffer,
    User,
    WebhookEvent,
    WebhookStatus,
)

router = APIRouter(prefix="/api/v1", tags=["app"])
PAGE_SIZE = 20
STORE_NAMES = {"shopee": "Shopee", "mercadolivre": "Mercado Livre", "amazon": "Amazon", "tiktok": "TikTok Shop",
               "aliexpress": "AliExpress"}


def money(value) -> str | None:
    return None if value is None else str(Decimal(value).quantize(Decimal("0.01")))


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def err(status: int, message: str, code: str) -> HTTPException:
    return HTTPException(status, detail={"message": message, "code": code})


# --------------------------------------------------------------------------- #
# Login
# --------------------------------------------------------------------------- #
class LoginIn(BaseModel):
    username: str = Field(max_length=255, description="E-mail (ou nome de usuário de acessos antigos)")
    password: str = Field(max_length=256)
    code: str | None = Field(None, max_length=12, description="Código do autenticador, se o 2FA estiver ligado")
    device: str = Field("Aplicativo", max_length=120, description="Nome do aparelho (ex.: “iPhone de Ana”)")


class GoogleIn(BaseModel):
    id_token: str = Field(max_length=4096)
    code: str | None = Field(None, max_length=12)
    device: str = Field("Aplicativo", max_length=120)


class AppleIn(BaseModel):
    identity_token: str = Field(max_length=4096, description="identityToken do sign_in_with_apple")
    code: str | None = Field(None, max_length=12)
    device: str = Field("Aplicativo", max_length=120)
    name: str | None = Field(None, max_length=120, description="Nome (a Apple só manda no 1º login); "
                                                               "não é usado aqui, reenvie em /auth/signup")


APPLE_NOT_CONFIGURED = "O login com Apple ainda não foi configurado no servidor."


def _apple_identity(token: str) -> apple_auth.AppleIdentity:
    if not settings.apple_login_enabled:
        raise err(503, APPLE_NOT_CONFIGURED, "apple_not_configured")
    try:
        return apple_auth.verify_identity_token(token, settings.apple_client_ids)
    except apple_auth.AppleAuthError as exc:
        raise unauthorized(str(exc), "apple_invalid") from exc


def _check_2fa(db: Session, admin: AdminUser, code: str | None, ip: str | None) -> None:
    if not admin.totp_enabled:
        return
    if not code:
        raise unauthorized("Digite o código do aplicativo autenticador.", "2fa_required")
    if ip_blocked(db, ip) or twofa_blocked(db, admin.id, ip):
        raise err(429, "Muitas tentativas. Aguarde alguns minutos.", "too_many_attempts")
    locked = db.get(AdminUser, admin.id, with_for_update=True, execution_options={ALL_ACCOUNTS: True})
    step = totp.verify(totp.load(locked.totp_secret), code, last_step=locked.totp_last_step)
    if step is None:
        register_failure(db, locked, ip, "admin_2fa_failed")
        db.commit()
        raise unauthorized("Código inválido. Confira o aplicativo e tente de novo.", "2fa_invalid")
    locked.totp_last_step = step


def _session_out(db: Session, admin: AdminUser, device: str, method: str, ip: str | None) -> dict:
    token, row = api_tokens.issue(db, admin, device, method, ip)
    complete_login(db, admin, ip)          # registra o login e faz commit
    return {"token": token, "token_type": "Bearer", "expires_at": iso(row.expires_at), **_me(db, admin)}


@router.post("/auth/login")
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    ip = client_ip(request)
    with tenancy.unscoped():
        admin, error = authenticate(db, body.username, body.password, ip)
        if admin is None:
            raise unauthorized(error or "Usuário ou senha inválidos.", "invalid_credentials")
        _check_2fa(db, admin, body.code, ip)
        return _session_out(db, admin, body.device, "senha", ip)


@router.post("/auth/google")
def login_google(body: GoogleIn, request: Request, db: Session = Depends(get_db)):
    if not settings.google_audiences:
        raise err(503, "O login com Google ainda não foi configurado no servidor.", "google_not_configured")
    ip = client_ip(request)
    try:
        ident = google_auth.verify_id_token(body.id_token, settings.google_audiences)
    except google_auth.GoogleAuthError as exc:
        raise unauthorized(str(exc), "google_invalid") from exc
    with tenancy.unscoped():
        admin, error = google_admin(db, ident, ip)
        if admin is None:
            raise unauthorized(error, "google_not_linked")
        _check_2fa(db, admin, body.code, ip)
        return _session_out(db, admin, body.device, "google", ip)


@router.post("/auth/apple")
def login_apple(body: AppleIn, request: Request, db: Session = Depends(get_db)):
    """Entrar com Apple: vale pelo identificador da Apple; no 1º login, pelo e-mail igual ao do acesso."""
    ident = _apple_identity(body.identity_token)
    ip = client_ip(request)
    with tenancy.unscoped():
        admin, error = apple_admin(db, ident, ip)
        if admin is None:
            raise unauthorized(error, "apple_not_linked")
        _check_2fa(db, admin, body.code, ip)
        return _session_out(db, admin, body.device, "apple", ip)


class SignupAccountIn(BaseModel):
    name: str = Field("", max_length=120)
    email: str = Field("", max_length=255, description="Não precisa com id_token (vem do Google)")
    phone: str = Field(max_length=30)
    document: str = Field(max_length=30, description="CPF ou CNPJ")
    password: str = Field("", max_length=256, description="Não precisa com id_token")
    id_token: str | None = Field(None, max_length=4096, description="Criar conta com Google")
    apple_identity_token: str | None = Field(None, max_length=4096, description="Criar conta com Apple")
    accept_terms: bool = False
    device: str = Field("Aplicativo", max_length=120)


@router.post("/auth/signup", status_code=201)
def create_account(body: SignupAccountIn, request: Request, db: Session = Depends(get_db)):
    """Cria a conta (plano Grátis) e já devolve o token do aparelho."""
    from core import signup

    ip = client_ip(request)
    google = apple = None
    if body.id_token and body.apple_identity_token:
        raise HTTPException(422, detail={"message": "Use só um: Google ou Apple.", "code": "signup_invalid",
                                         "errors": ["Use só um: Google ou Apple."]})
    if body.apple_identity_token:
        apple = _apple_identity(body.apple_identity_token)
    if body.id_token:
        if not settings.google_audiences:
            raise err(503, "O login com Google ainda não foi configurado no servidor.", "google_not_configured")
        try:
            google = google_auth.verify_id_token(body.id_token, settings.google_audiences)
        except google_auth.GoogleAuthError as exc:
            raise unauthorized(str(exc), "google_invalid") from exc
    with tenancy.unscoped():
        try:
            admin = signup.create_account(db, name=body.name, email=body.email, phone=body.phone,
                                          document=body.document, password=body.password,
                                          accept_terms=body.accept_terms, ip=ip, google=google, apple=apple)
        except signup.SignupError as exc:
            db.rollback()
            raise HTTPException(422, detail={"message": str(exc), "code": "signup_invalid",
                                             "errors": exc.errors}) from exc
        return _session_out(db, admin, body.device, "google" if google else "apple" if apple else "senha", ip)


class ForgotIn(BaseModel):
    email: str = Field(max_length=255)


@router.post("/auth/forgot", status_code=202)
def forgot(body: ForgotIn, request: Request, db: Session = Depends(get_db)):
    """Manda o link de nova senha por e-mail (a troca é feita no site). Sempre 202: não revela quem tem conta."""
    from core import password_reset

    with tenancy.unscoped():
        password_reset.request_reset(db, body.email, client_ip(request))
    return {"message": "Se existir uma conta com esse e-mail, o link chega em instantes."}


@router.post("/auth/logout", status_code=204)
def logout(user: ApiUser = Depends(api_user_any), db: Session = Depends(get_db)):
    api_tokens.revoke(db, user.admin_id, user.token_id)
    db.commit()


# --------------------------------------------------------------------------- #
# Eu, aparelhos
# --------------------------------------------------------------------------- #
def _admin(db: Session, user: ApiUser) -> AdminUser:
    admin = db.get(AdminUser, user.admin_id, execution_options={ALL_ACCOUNTS: True})
    if admin is None:
        raise unauthorized()
    return admin


def _me(db: Session, admin: AdminUser) -> dict:
    account = db.get(Account, admin.account_id)
    return {
        "user": {"id": admin.id, "username": admin.username, "email": admin.email,
                 "is_superuser": admin.is_superuser, "totp_enabled": admin.totp_enabled,
                 "google_email": admin.google_email},
        "account": {"id": account.id, "name": account.name, "plan": account.plan,
                    "phone": lgpd.masked_phone(account.phone) or None,
                    "document": lgpd.masked_document(account) or None,
                    "deletion_requested_at": iso(account.deletion_requested_at)} if account else None,
        "signup": {"missing": lgpd.missing(admin, account), "terms_version": lgpd.terms_version(),
                   "terms_accepted_at": iso(admin.terms_accepted_at),
                   "terms_url": f"{settings.public_base_url}/termos", "privacy_url": f"{settings.public_base_url}/privacidade"},
        "plan": _plan_out(db, account),
        "app_name": settings.app_name,
    }


def _plan_out(db: Session, account: Account | None) -> dict | None:
    from core import plans

    if account is None:
        return None
    if plans.expire_if_overdue(account):
        db.commit()
    p = plans.for_account(account)
    q = plans.quota(db, p, utcnow(), account.id)
    if account.is_platform:
        q = {**q, "limit": None, "left": None, "reached": False}
    return {"key": p.key, "name": p.name, "price": float(p.price), "max_offer_bots": p.max_offer_bots,
            "whatsapp": p.whatsapp, "daily_posts": None if account.is_platform else p.daily_posts,
            "posts_today": q["used"], "posts_left": q["left"], "limit_reached": q["reached"],
            "paid_until": iso(account.paid_until), "notice": _plan_notice_out(account)}


def _plan_notice_out(account: Account) -> dict | None:
    """Aviso de plano que acabou ('expired') ou que vai vencer ('expiring'). Campo novo: apps antigos ignoram."""
    from core import plans

    n = plans.expiry_notice(account)
    if n is None:
        return None
    return {"kind": n["kind"], "plan": n["plan_key"], "plan_name": n["plan"], "at": iso(n["at"])}


@router.get("/plans")
def plans_view(user: ApiUser = Depends(api_user_any), db: Session = Depends(get_db)):
    """Planos para a tela "Meu plano" do app. checkout_url vazio = pagamento online ainda não configurado."""
    from core import plans

    account = db.get(Account, user.account_id)
    return {"current": _plan_out(db, account),
            "plans": [{"key": p.key, "name": p.name, "price": p.price, "tagline": p.tagline,
                       "features": list(p.features), "max_offer_bots": p.max_offer_bots, "whatsapp": p.whatsapp,
                       "daily_posts": p.daily_posts, "checkout_url": None}   # campo mantido por compatibilidade: o app não vende plano
                      for p in plans.PLANS.values()]}


class SignupIn(BaseModel):
    name: str = Field("", max_length=120)
    phone: str = Field("", max_length=30)
    document: str = Field("", max_length=30, description="CPF ou CNPJ (com ou sem pontuação)")
    accept_terms: bool = False


@router.post("/signup")
def signup(body: SignupIn, request: Request, user: ApiUser = Depends(api_user_any), db: Session = Depends(get_db)):
    """Completa o cadastro (telefone, CPF/CNPJ) e registra o aceite dos termos em vigor."""
    from admin.views.lgpd import save_signup

    account = db.get(Account, user.account_id, with_for_update=True)
    admin = db.get(AdminUser, user.admin_id, with_for_update=True, execution_options={ALL_ACCOUNTS: True})
    errors = save_signup(db, admin, account, name=body.name, phone=body.phone, document=body.document,
                         accept=body.accept_terms, ip=client_ip(request))
    if errors:
        db.rollback()
        raise HTTPException(422, detail={"message": " ".join(errors), "code": "signup_invalid", "errors": errors})
    log_event(db, "signup_completed", admin_user_id=admin.id, ip_address=client_ip(request),
              terms_version=admin.terms_version, via="app")
    db.commit()
    return _me(db, admin)


@router.get("/account/export")
def account_export(user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    """Cópia dos dados da conta (LGPD: acesso e portabilidade)."""
    from admin.views.lgpd import export_data

    return export_data(db, _admin(db, user))


class DeleteRequestIn(BaseModel):
    password: str = Field("", max_length=256)


def _deletion_refused(exc: lgpd.DeletionRefused) -> HTTPException:
    if exc.code == "invalid_password":
        return err(422, "Senha incorreta.", "invalid_password")
    if exc.code == "platform":
        return err(403, str(exc), "forbidden")
    return err(403, "Só o administrador principal da conta pode pedir a exclusão.", "forbidden")


@router.post("/account/delete-request")
def account_delete_request(body: DeleteRequestIn, request: Request, user: ApiUser = Depends(api_user_any),
                           db: Session = Depends(get_db)):
    """Pede a exclusão da conta (LGPD), igual a Minha conta no site. Vale com o cadastro incompleto."""
    account = db.get(Account, user.account_id, with_for_update=True)
    admin = _admin(db, user)
    try:
        if lgpd.request_deletion(admin, account, body.password):
            log_event(db, "account_deletion_requested", admin_user_id=admin.id, ip_address=client_ip(request),
                      via="app")
    except lgpd.DeletionRefused as exc:
        db.rollback()
        raise _deletion_refused(exc) from exc
    db.commit()
    return _me(db, admin)


@router.post("/account/delete-request/cancel")
def account_delete_cancel(request: Request, user: ApiUser = Depends(api_user_any), db: Session = Depends(get_db)):
    account = db.get(Account, user.account_id, with_for_update=True)
    admin = _admin(db, user)
    if not admin.is_superuser:
        raise err(403, "Só o administrador principal da conta pode cancelar o pedido.", "forbidden")
    if lgpd.cancel_deletion(admin, account):
        log_event(db, "account_deletion_cancelled", admin_user_id=admin.id, ip_address=client_ip(request), via="app")
    db.commit()
    return _me(db, admin)


@router.get("/me")
def me(user: ApiUser = Depends(api_user_any), db: Session = Depends(get_db)):
    return _me(db, _admin(db, user))


@router.get("/devices")
def devices(user: ApiUser = Depends(api_user_any), db: Session = Depends(get_db)):
    return {"items": [{"id": t.id, "device": t.device, "method": t.method, "current": t.id == user.token_id,
                       "created_at": iso(t.created_at), "last_used_at": iso(t.last_used_at)}
                      for t in api_tokens.for_admin(db, user.admin_id)]}


@router.delete("/devices/{token_id}", status_code=204)
def device_revoke(token_id: int, user: ApiUser = Depends(api_user_any), db: Session = Depends(get_db)):
    if not api_tokens.revoke(db, user.admin_id, token_id):
        raise err(404, "Aparelho não encontrado.", "not_found")
    log_event(db, "api_token_revoked", admin_user_id=user.admin_id, token_id=token_id)
    db.commit()


# --------------------------------------------------------------------------- #
# Push (FCM): o app registra o token do aparelho; os avisos do sistema chegam como notificação
# --------------------------------------------------------------------------- #
class PushRegisterIn(BaseModel):
    token: str = Field(min_length=20, max_length=512)
    platform: Literal["android", "ios"]


class PushUnregisterIn(BaseModel):
    token: str = Field(min_length=1, max_length=512)


@router.post("/push/register", status_code=204)
def push_register(body: PushRegisterIn, user: ApiUser = Depends(api_user_any), db: Session = Depends(get_db)):
    push.register(db, user.token_id, body.token.strip(), body.platform)
    db.commit()


@router.delete("/push/register", status_code=204)
def push_unregister(body: PushUnregisterIn, user: ApiUser = Depends(api_user_any), db: Session = Depends(get_db)):
    push.unregister(db, user.admin_id, body.token.strip())
    db.commit()


@router.post("/push/test")
def push_test(user: ApiUser = Depends(api_user_any)):
    """Manda uma notificação de teste aos aparelhos de quem chamou (não aos outros administradores)."""
    if not push.enabled():
        return {"enabled": False, "sent": 0}
    sent = push.notify_account(user.account_id, settings.app_name or "ShotPromo",
                               "Teste: as notificações estão funcionando.", "test", "/home", admin_id=user.admin_id)
    return {"enabled": True, "sent": sent}


# --------------------------------------------------------------------------- #
# Configuração do app e atalho para o painel do site
# --------------------------------------------------------------------------- #
APP_CONFIG_MAX_AGE = 300


@router.get("/app/config")
def app_config_view(response: Response, db: Session = Depends(get_db)):
    """Público (sem token): versões, lojas, manutenção, telas ligadas e o menu de atalhos do site."""
    response.headers["Cache-Control"] = f"public, max-age={APP_CONFIG_MAX_AGE}"
    return app_config.public(db)


WEB_SESSION_PER_MINUTE = 10


@router.get("/platform/health")
def platform_health(user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    """Saúde da plataforma (só a equipe: administrador principal da conta da plataforma)."""
    from core import health

    own = db.get(Account, user.account_id)
    if own is None or not own.is_platform:
        raise err(403, "Só a equipe da plataforma pode ver isto.", "forbidden")
    with tenancy.unscoped():
        return health.build(db)


class WebSessionIn(BaseModel):
    next: str = Field("/admin/", max_length=2000, description="Caminho do painel (começa com /admin/)")


@router.post("/web-session")
def web_session(body: WebSessionIn, request: Request, user: ApiUser = Depends(api_user),
                db: Session = Depends(get_db)):
    """Link de uso único (60 s) que abre o painel do site já logado, no caminho `next`."""
    if not web_login.valid_next(body.next):
        raise err(422, "Endereço do painel inválido. Use um caminho que comece com /admin/.", "invalid_next")
    ip = client_ip(request)
    recent = db.scalar(select(func.count(AccessLog.id)).where(
        AccessLog.action == "app_web_session_issued", AccessLog.admin_user_id == user.admin_id,
        AccessLog.created_at > utcnow() - timedelta(seconds=60))) or 0
    if recent >= WEB_SESSION_PER_MINUTE:
        raise err(429, "Muitos pedidos seguidos. Aguarde um instante e tente de novo.", "too_many_attempts")
    token, row = web_login.issue(db, admin_user_id=user.admin_id, account_id=user.account_id,
                                 next_path=body.next, ip=ip)
    log_event(db, "app_web_session_issued", admin_user_id=user.admin_id, ip_address=ip, next=body.next,
              api_token_id=user.token_id)
    db.commit()
    return {"url": f"{settings.public_base_url}/admin/app-login?t={token}", "expires_at": iso(row.expires_at)}


# --------------------------------------------------------------------------- #
# Painel
# --------------------------------------------------------------------------- #
@router.get("/dashboard")
def dashboard(user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    from admin.views.offers import shopee_report_for, shopee_summary
    from offers import finance

    now = utcnow()
    day_ago, month_ago = now - timedelta(hours=24), now - timedelta(days=30)
    paid = Order.status == OrderStatus.PAID
    report = shopee_report_for(db)
    today = shopee_summary(db, report, 1)
    fin = finance.build(db, report.rows if report is not None and report.available else None, "30", now)
    bots = db.scalars(select(OfferBot)).all()
    values = settings_service.get_all(db)
    count = lambda stmt: db.scalar(stmt) or 0  # noqa: E731
    attention = (
        count(select(func.count(Order.id)).where(paid, Order.delivered_at.is_(None)))
        + count(select(func.count(WebhookEvent.id)).where(WebhookEvent.status == WebhookStatus.FAILED,
                                                          WebhookEvent.created_at >= month_ago))
        + count(select(func.count(OfferPost.id)).where(OfferPost.status == OfferStatus.FAILED,
                                                       OfferPost.updated_at >= day_ago)))
    return {
        "shopee_connected": report is not None,
        "commission_today": money(today["commission"]) if today else None,
        "orders_today": today["orders"] if today else None,
        "earned_30d": money(fin["total"]),
        "posts_24h": count(select(func.count(OfferPost.id)).where(OfferPost.posted_at >= day_ago)),
        "whatsapp_24h": count(select(func.count(OfferPost.id)).where(OfferPost.wa_sent_at >= day_ago)),
        "bots_active": sum(1 for b in bots if b.is_active),
        "bots_total": len(bots),
        "offers_module_online": alert_service.bot_online(values, key=alert_service.OFFERS_HEARTBEAT),
        "offers_waiting": count(select(func.count(OfferPost.id)).where(OfferPost.status == OfferStatus.NEW)),
        "attention": attention,
        "sales_30d": money(count(select(func.coalesce(func.sum(Order.amount), 0))
                                 .where(paid, Order.paid_at >= month_ago))),
        "clients": count(select(func.count(User.id))),
        "daily": _series(fin),
    }


def _series(fin: dict) -> list[dict]:
    chart = fin.get("chart")
    if not chart:
        return []
    out = []
    for bar in chart["bars"]:
        segs = {s.key: s.value for s in bar.segs}
        out.append({"day": bar.day.isoformat(), "shopee": money(segs.get("shopee", 0)),
                    "sales": money(segs.get("vendas", 0)), "total": money(bar.total)})
    return out


@router.get("/finance")
def finance_view(period: Literal["hoje", "7", "30", "mes", "90"] = "mes", user: ApiUser = Depends(api_user),
                 db: Session = Depends(get_db)):
    from admin.views.offers import shopee_report_for
    from offers import finance

    values = settings_service.get_all(db)
    report = shopee_report_for(db)
    f = finance.build(db, report.rows if report and report.available else None, period, utcnow(),
                      shopee_connected=report is not None,
                      other_stores={"Mercado Livre": bool(values.get("ml_app_id")),
                                    "Amazon": bool(values.get("amazon_credential_id")),
                                    "TikTok Shop": bool(values.get("tiktok_refresh_token"))})
    return {
        "period": f["period"], "label": f["label"], "start": f["start"].isoformat(), "end": f["end"].isoformat(),
        "total": money(f["total"]), "confirmed": money(f["confirmed"]), "pending": money(f["pending"]),
        "cancelled": money(f["cancelled"]), "orders": f["orders"], "cancelled_orders": f["cancelled_orders"],
        "sales": money(f["sales"]), "sales_count": f["sales_count"], "avg_day": money(f["avg_day"]),
        "forecast": money(f["forecast"]),
        "report_error": report.error if report is not None and not report.available else None,
        "updated_at": iso(report.fetched_at) if report is not None and report.available else None,
        "daily": _series(f),
        "products": [{"name": n, "qty": q, "commission": money(v)} for n, q, v in f["products"]],
        "published": [{"title": t, "store": p, "posts": n} for t, p, n in f["published"]],
        "stores": [{"name": s["name"], "connected": s["connected"], "commission": money(s["value"]),
                    "orders": s["orders"]} for s in f["stores"]],
        "plans": [{"name": n, "total": money(v)} for n, v in f["plans"]],
    }


# --------------------------------------------------------------------------- #
# Bots de promoção
# --------------------------------------------------------------------------- #
def _bot(db: Session, bot_id: int, lock: bool = False) -> OfferBot:
    stmt = select(OfferBot).options(selectinload(OfferBot.targets)).where(OfferBot.id == bot_id)
    bot = db.scalar(stmt.with_for_update() if lock else stmt)
    if bot is None:
        raise err(404, "Bot não encontrado.", "not_found")
    return bot


@router.get("/bots")
def bots(user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    from offers import bots as bot_service
    from offers import collector, overview

    rows = db.scalars(select(OfferBot).options(selectinload(OfferBot.targets)).order_by(OfferBot.id)).all()
    values = settings_service.get_all(db)
    online = alert_service.bot_online(values, key=alert_service.OFFERS_HEARTBEAT)
    now = utcnow()
    items = []
    for b in rows:
        c = overview.build(b, bot_service.config_for(db, b), collector.stats(b.id), online, now)
        items.append({
            "id": b.id, "name": b.name, "is_active": b.is_active, "telegram_username": b.telegram_username,
            "level": c.level, "level_label": c.level_label, "problems": c.problems, "stores": c.stores,
            "telegram_targets": c.tg_count, "whatsapp_targets": c.wa_count,
            "posted_24h": c.stats.get("posted_24h", 0), "whatsapp_24h": c.stats.get("wa_24h", 0),
            "queued": c.stats.get("queued", 0), "waiting": c.stats.get("new", 0),
            "last_post_at": iso(c.last_post_at), "next_search_at": iso(c.next_search_at),
            "setup": {"done": c.done_steps, "required": c.required_steps,
                      "steps": [{"key": s.key, "label": s.label, "done": s.done, "optional": s.optional}
                                for s in c.steps]},
        })
    return {"offers_module_online": online, "items": items}


@router.post("/bots/{bot_id}/toggle")
def bot_toggle(bot_id: int, request: Request, user: ApiUser = Depends(api_superuser), db: Session = Depends(get_db)):
    bot = _bot(db, bot_id, lock=True)
    if not bot.is_active and not any(t.is_active for t in bot.targets):
        raise err(409, "Antes de ligar, cadastre pelo menos um destino (canal do Telegram ou grupo do WhatsApp).",
                  "no_targets")
    bot.is_active = not bot.is_active
    bot.state = {k: v for k, v in (bot.state or {}).items() if k != "paused_by_all"}
    log_event(db, "offer_bot_toggled", admin_user_id=user.admin_id, ip_address=client_ip(request), bot_id=bot.id,
              active=bot.is_active, via="app")
    db.commit()
    return {"id": bot.id, "is_active": bot.is_active}


# --------------------------------------------------------------------------- #
# Ofertas
# --------------------------------------------------------------------------- #
def _offer_out(post: OfferPost) -> dict:
    o = post.offer
    return {
        "offer_id": o.id, "bot_id": post.bot_id, "status": post.status.value, "title": o.title,
        "store": o.platform, "store_name": STORE_NAMES.get(o.platform, o.platform),
        "price": money(o.price), "original_price": money(o.original_price), "discount_pct": o.discount_pct,
        "image_url": o.image_url, "product_url": o.product_url, "affiliate_url": o.affiliate_url,
        "headline": o.headline, "coupon": o.coupon, "free_shipping": o.free_shipping,
        "rating": str(o.rating) if o.rating is not None else None, "sold": o.sold, "price_note": o.price_note,
        "queued_at": iso(post.queued_at), "posted_at": iso(post.posted_at), "error": post.error,
        "whatsapp_status": post.wa_status.value,
    }


@router.get("/offers")
def offers(bot: int | None = None, status: Literal["new", "queued", "posted", "discarded", "failed", "all"] = "new",
           page: int = Query(1, ge=1, le=10000), user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    current = _bot(db, bot) if bot else db.scalar(select(OfferBot).order_by(OfferBot.id))
    if current is None:
        return {"bot_id": None, "status": status, "page": 1, "pages": 0, "total": 0, "items": []}
    stmt = (select(OfferPost).options(selectinload(OfferPost.offer))
            .join(PromoOffer, PromoOffer.id == OfferPost.offer_id).where(OfferPost.bot_id == current.id))
    if status != "all":
        stmt = stmt.where(OfferPost.status == OfferStatus(status))
    if status == "posted":
        stmt = stmt.order_by(OfferPost.posted_at.desc().nulls_last())
    elif status == "queued":
        stmt = stmt.order_by(OfferPost.queued_at)
    else:
        stmt = stmt.order_by(PromoOffer.discount_pct.desc().nulls_last(), OfferPost.id.desc())
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    posts = db.scalars(stmt.limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)).all()
    return {"bot_id": current.id, "status": status, "page": page, "pages": -(-total // PAGE_SIZE), "total": total,
            "items": [_offer_out(p) for p in posts]}


Target = Literal["both", "telegram", "whatsapp"]


class ImportIn(BaseModel):
    bot_id: int
    link: str = Field(max_length=500)
    headline: str = Field("", max_length=120)
    coupon: str = Field("", max_length=40)
    target: Literal["prepare", "both", "telegram", "whatsapp"] = "prepare"


@router.post("/offers/import")
def offer_import(body: ImportIn, request: Request, user: ApiUser = Depends(api_user), db: Session = Depends(get_db)):
    """Post pelo link: a API da loja traz foto, preço e título. target=prepare só prepara (aparece em "new")."""
    from admin.views.offers import amazon_client_factory, ml_client_factory, shopee_client_factory
    from offers import collector, converter

    _bot(db, body.bot_id)
    db.rollback()
    text = body.link.strip()
    if body.headline.strip():
        text += f"\nchamada: {body.headline.strip()}"
    if body.coupon.strip():
        text += f"\ncupom: {body.coupon.strip()}"
    try:
        preview = converter.import_link(body.bot_id, text, client_factory=ml_client_factory,
                                        shopee_factory=shopee_client_factory, amazon_factory=amazon_client_factory)
    except converter.ConvertError as exc:
        raise err(422, str(exc), "import_failed") from exc
    queued = False
    if body.target != "prepare":
        queued = collector.queue_post(preview.offer_id, body.bot_id, telegram=body.target in ("both", "telegram"),
                                      whatsapp_too=body.target in ("both", "whatsapp"), admin_id=user.admin_id,
                                      ip=client_ip(request), first=True)
    return {"offer_id": preview.offer_id, "bot_id": body.bot_id, "queued": queued, "caption": preview.caption,
            "image_url": preview.image_url, "link": preview.link, "discount_pct": preview.discount_pct}


class QueueIn(BaseModel):
    target: Target = "both"


@router.post("/bots/{bot_id}/offers/{offer_id}/queue")
def offer_queue(bot_id: int, offer_id: int, body: QueueIn, request: Request, user: ApiUser = Depends(api_user),
                db: Session = Depends(get_db)):
    from offers import collector

    _bot(db, bot_id)
    offer = db.get(PromoOffer, offer_id)
    if offer is None:
        raise err(404, "Oferta não encontrada.", "not_found")
    if collector.needs_affiliate_link(offer):
        raise err(409, "Cole o seu link de afiliado do Mercado Livre (meli.la) no painel antes de publicar.",
                  "affiliate_link_required")
    db.rollback()
    ok = collector.queue_post(offer_id, bot_id, telegram=body.target in ("both", "telegram"),
                              whatsapp_too=body.target in ("both", "whatsapp"), admin_id=user.admin_id,
                              ip=client_ip(request))
    if not ok:
        raise err(409, "A oferta já está na fila ou o bot não tem destinos ativos.", "not_queued")
    return {"queued": True}


@router.post("/bots/{bot_id}/offers/{offer_id}/discard")
def offer_discard(bot_id: int, offer_id: int, request: Request, user: ApiUser = Depends(api_user),
                  db: Session = Depends(get_db)):
    from offers import collector

    _bot(db, bot_id)
    if db.get(PromoOffer, offer_id) is None:
        raise err(404, "Oferta não encontrada.", "not_found")
    db.rollback()
    collector.discard_post(offer_id, bot_id, user.admin_id, client_ip(request))
    return {"discarded": True}
