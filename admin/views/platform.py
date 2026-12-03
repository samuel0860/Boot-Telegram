"""PLATAFORMA: os clientes (contas) que assinam o sistema.

Só a equipe da plataforma (administradores da conta principal) vê esta área. Aqui dá para
criar uma conta à mão, mudar o plano, suspender/reativar e "entrar" na conta de um cliente
para dar suporte (o painel passa a mostrar os dados dele até você clicar em "Voltar").
"""
from __future__ import annotations

import secrets
import string
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from admin.auth import current_admin, hash_password, verify_csrf
from admin.common import audit, flash, redirect, render
from config import settings
from core import app_config, kiwify, lgpd, plans
from core.audit import utcnow
from core.tenancy import ALL_ACCOUNTS
from database import get_db
from models import Account, AccountStatus, AdminUser, ApiToken, OfferBot, OfferPost

router = APIRouter()
EMAIL_RE = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"


def require_platform(admin: AdminUser = Depends(current_admin), db: Session = Depends(get_db)) -> AdminUser:
    own = db.get(Account, admin.account_id)
    if own is None or not own.is_platform or not admin.is_superuser:
        raise HTTPException(status_code=403, detail="Área da plataforma.")
    return admin


def temp_password() -> str:
    """Senha provisória forte (letras, números e símbolo), fácil de digitar."""
    alphabet = string.ascii_letters + string.digits
    core = "".join(secrets.choice(alphabet) for _ in range(12))
    return f"{core[:6]}-{core[6:]}!"


def create_account(db: Session, name: str, email: str, plan: str, **extra) -> tuple[Account, str]:
    """Cria a conta do cliente + o administrador dele (login = e-mail). Devolve a senha provisória."""
    account = Account(name=name.strip()[:120], email=email, plan=plan if plan in plans.PLANS else plans.DEFAULT_PLAN,
                      **extra)
    db.add(account)
    db.flush()
    password = temp_password()
    db.add(AdminUser(account_id=account.id, username=email[:64], email=email, is_superuser=True,
                     password_hash=hash_password(password)))
    db.flush()
    return account, password


def _count(db: Session, model) -> dict[int, int]:
    rows = db.execute(select(model.account_id, func.count()).group_by(model.account_id)
                      .execution_options(**{ALL_ACCOUNTS: True})).all()
    return dict(rows)


ACTIVE_DAYS = 7


def _activity(db: Session) -> dict[int, dict]:
    """Uso de cada conta: último login no site, último uso do app e posts dos bots nos últimos 7 dias.
    "Usando ativamente" = entrou no painel/app OU os bots publicaram nos últimos 7 dias."""
    opts = {ALL_ACCOUNTS: True}
    since = utcnow() - timedelta(days=ACTIVE_DAYS)
    out: dict[int, dict] = {}

    def put(rows, key):
        for acc, value in rows:
            out.setdefault(acc, {})[key] = value

    put(db.execute(select(AdminUser.account_id, func.max(AdminUser.last_login_at)).group_by(AdminUser.account_id)
                   .execution_options(**opts)).all(), "login")
    put(db.execute(select(ApiToken.account_id, func.max(ApiToken.last_used_at)).group_by(ApiToken.account_id)
                   .execution_options(**opts)).all(), "app")
    put(db.execute(select(OfferPost.account_id, func.count()).where(OfferPost.posted_at >= since)
                   .group_by(OfferPost.account_id).execution_options(**opts)).all(), "posts_7d")
    for info in out.values():
        seen = max((d for d in (info.get("login"), info.get("app")) if d), default=None)
        info["last_seen"] = seen
        info["active"] = bool((seen and seen >= since) or info.get("posts_7d"))
    return out


@router.get("/platform", response_class=HTMLResponse)
def platform_home(request: Request, admin: AdminUser = Depends(require_platform), db: Session = Depends(get_db)):
    accounts = db.scalars(select(Account).order_by(Account.is_platform.desc(), Account.created_at.desc())).all()
    stats = {
        "total": sum(1 for a in accounts if not a.is_platform),
        "active": sum(1 for a in accounts if not a.is_platform and a.status == AccountStatus.ACTIVE),
        "mrr": sum(plans.for_account(a).price for a in accounts if not a.is_platform and a.status == AccountStatus.ACTIVE),
    }
    activity = _activity(db)
    stats["in_use"] = sum(1 for a in accounts if not a.is_platform and activity.get(a.id, {}).get("active"))
    stats["deletion"] = [a for a in accounts if a.deletion_requested_at]
    signup = {a.id: not a.is_platform and not (a.phone and a.document_enc) for a in accounts}
    return render(request, "admin/platform.html", admin, accounts=accounts, plans=plans.PLANS, stats=stats,
                  bots=_count(db, OfferBot), admins=_count(db, AdminUser), activity=activity, signup_pending=signup,
                  masked_doc=lgpd.masked_document, kiwify_url=kiwify.webhook_url(),
                  mail_ok=settings.mail_enabled, checkout={k: p.checkout_url for k, p in plans.PLANS.items()},
                  new_password=request.session.pop("new_account_password", None),
                  app_cfg=app_config.load(db), app_features=app_config.FEATURES,
                  google_app=bool(settings.google_audiences), apple_app=settings.apple_login_enabled)


@router.get("/platform/health", response_class=HTMLResponse)
def platform_health(request: Request, admin: AdminUser = Depends(require_platform), db: Session = Depends(get_db)):
    """Saúde da plataforma: fila parada, ciclos falhando, lojas fora do ar e WhatsApp caído, por cliente."""
    from core import health, tenancy

    with tenancy.unscoped():
        report = health.build(db)
    return render(request, "admin/platform_health.html", admin, report=report, generated=utcnow())


@router.post("/platform/app")
def platform_app(request: Request, min_version: str = Form(..., max_length=20),
                 latest_version: str = Form(..., max_length=20), store_android: str = Form("", max_length=500),
                 store_ios: str = Form("", max_length=500), maintenance_message: str = Form("", max_length=600),
                 features: list[str] = Form([]), _csrf: None = Depends(verify_csrf),
                 admin: AdminUser = Depends(require_platform), db: Session = Depends(get_db)):
    """Configuração do app (GET /api/v1/app/config): versões, lojas, aviso de manutenção e telas ligadas."""
    values, errors = app_config.validate(min_version=min_version, latest_version=latest_version,
                                         store_android=store_android, store_ios=store_ios,
                                         maintenance_message=maintenance_message, features_on=features)
    if errors:
        flash(request, " ".join(errors), "error")
        return redirect("/admin/platform#app")
    app_config.save(db, values)
    audit(db, request, admin, "platform_app_config", min_version=values["min_version"],
          latest_version=values["latest_version"], maintenance=bool(values["maintenance_message"]),
          features_off=values["features_off"])
    db.commit()
    flash(request, "Configuração do app salva. O app recebe em até 5 minutos.")
    return redirect("/admin/platform#app")


@router.post("/platform/accounts/create")
def platform_create(request: Request, name: str = Form(..., max_length=120), email: str = Form(..., max_length=255),
                    plan: str = Form(plans.DEFAULT_PLAN), _csrf: None = Depends(verify_csrf),
                    admin: AdminUser = Depends(require_platform), db: Session = Depends(get_db)):
    import re

    email = email.strip().lower()
    if not name.strip() or not re.match(EMAIL_RE, email):
        flash(request, "Informe o nome e um e-mail válido.", "error")
        return redirect("/admin/platform")
    try:
        account, password = create_account(db, name, email, plan)
    except IntegrityError:
        db.rollback()
        flash(request, "Já existe um acesso com esse e-mail.", "error")
        return redirect("/admin/platform")
    audit(db, request, admin, "platform_account_created", account_id_created=account.id, plan=account.plan)
    db.commit()
    request.session["new_account_password"] = {"email": email, "password": password, "name": account.name}
    flash(request, f"Conta “{account.name}” criada.")
    return redirect("/admin/platform")


def _account(db: Session, account_id: int) -> Account:
    account = db.get(Account, account_id, with_for_update=True)
    if account is None:
        raise HTTPException(404)
    return account


@router.post("/platform/accounts/{account_id}/plan")
def platform_plan(account_id: int, request: Request, plan: str = Form(...), _csrf: None = Depends(verify_csrf),
                  admin: AdminUser = Depends(require_platform), db: Session = Depends(get_db)):
    account = _account(db, account_id)
    if plan not in plans.PLANS:
        raise HTTPException(400)
    account.plan = plan
    audit(db, request, admin, "platform_account_plan", target_account=account.id, plan=plan)
    db.commit()
    flash(request, f"“{account.name}” agora está no plano {plans.spec(plan).name}.")
    return redirect("/admin/platform")


@router.post("/platform/accounts/{account_id}/status")
def platform_status(account_id: int, request: Request, status: str = Form(...), _csrf: None = Depends(verify_csrf),
                    admin: AdminUser = Depends(require_platform), db: Session = Depends(get_db)):
    account = _account(db, account_id)
    if account.is_platform or status not in {s.value for s in AccountStatus}:
        flash(request, "A conta principal não pode ser suspensa.", "error")
        return redirect("/admin/platform")
    account.status = AccountStatus(status)
    audit(db, request, admin, "platform_account_status", target_account=account.id, status=status)
    db.commit()
    flash(request, f"“{account.name}”: {'ativa' if account.is_active else 'suspensa — o login e os bots param'}.")
    return redirect("/admin/platform")


@router.post("/platform/accounts/{account_id}/enter")
def platform_enter(account_id: int, request: Request, _csrf: None = Depends(verify_csrf),
                   admin: AdminUser = Depends(require_platform), db: Session = Depends(get_db)):
    account = _account(db, account_id)
    request.session["account_id"] = account.id
    audit(db, request, admin, "platform_support_enter", target_account=account.id)
    db.commit()
    flash(request, f"Você está dentro da conta “{account.name}” (suporte). Tudo o que fizer vale para ela.", "warn")
    return redirect("/admin/")


@router.post("/platform/leave")
def platform_leave(request: Request, _csrf: None = Depends(verify_csrf), admin: AdminUser = Depends(current_admin)):
    request.session["account_id"] = admin.account_id
    return redirect("/admin/platform")
