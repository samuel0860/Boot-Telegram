"""Login, verificação em duas etapas e logout."""
from __future__ import annotations

import secrets
import time

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from admin import totp
from admin.auth import (
    GOOGLE_NOT_LINKED,
    app_link_blocked,
    authenticate,
    client_ip,
    complete_login,
    get_csrf_token,
    google_admin,
    ip_blocked,
    login_session,
    register_failure,
    twofa_blocked,
    verify_csrf,
)
from admin.common import flash, redirect, render
from config import settings
from core import google_auth, tenancy, web_login
from core.audit import log_event, utcnow
from core.tenancy import ALL_ACCOUNTS
from database import get_db
from models import (
    Account,
    AdminUser,
)

router = APIRouter()


# --------------------------------------------------------------------------- #
# Login
# --------------------------------------------------------------------------- #
@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if request.session.get("admin_id"):
        return redirect("/admin/")
    return render(request, "admin/login.html", None, error=None)


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(..., max_length=255),
    password: str = Form(..., max_length=256),
    _csrf: None = Depends(verify_csrf),
    db: Session = Depends(get_db),
):
    admin, error = authenticate(db, username, password, client_ip(request))
    if admin is None:
        return render(request, "admin/login.html", None, error=error)
    return _start_session(request, admin)


PENDING_2FA_SECONDS = 300


def _start_session(request: Request, admin: AdminUser):
    """Termina o login (senha ou Google): pede o 2FA se estiver ligado."""
    if admin.totp_enabled:
        request.session.clear()
        request.session["pending_2fa"] = {"id": admin.id, "exp": int(time.time()) + PENDING_2FA_SECONDS}
        get_csrf_token(request)
        return redirect("/admin/login/2fa")
    login_session(request, admin)
    return redirect("/admin/")


# --------------------------------------------------------------------------- #
# Entrar com Google (e conectar o Google na conta já logada)
# --------------------------------------------------------------------------- #
GOOGLE_CALLBACK = "/admin/login/google/callback"


@router.get("/login/google")
def google_start(request: Request, mode: str = "login"):
    if not settings.google_login_enabled:
        flash(request, "O login com Google ainda não foi configurado neste servidor.", "error")
        return redirect("/admin/account" if mode == "link" else "/admin/login")
    if mode == "link" and not request.session.get("admin_id"):
        return redirect("/admin/login")
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    request.session["google_oauth"] = {"state": state, "nonce": nonce, "mode": "link" if mode == "link" else "login",
                                       "exp": int(time.time()) + 600}
    return redirect(google_auth.auth_url(settings.google_client_id, settings.public_base_url + GOOGLE_CALLBACK,
                                         state, nonce))


@router.get(GOOGLE_CALLBACK.removeprefix("/admin"))
def google_callback(request: Request, code: str = "", state: str = "", db: Session = Depends(get_db)):
    data = request.session.pop("google_oauth", None) or {}
    linking = data.get("mode") == "link"
    back = "/admin/account" if linking else "/admin/login"
    if (not code or not data or data.get("exp", 0) < time.time()
            or not secrets.compare_digest(str(data.get("state", "")), state)):
        flash(request, "O login com Google foi cancelado ou expirou. Tente de novo.", "error")
        return redirect(back)
    try:
        id_token = google_auth.exchange_code(code, settings.google_client_id, settings.google_client_secret,
                                             settings.public_base_url + GOOGLE_CALLBACK)
        ident = google_auth.verify_id_token(id_token, {settings.google_client_id}, nonce=data.get("nonce"))
    except google_auth.GoogleAuthError as exc:
        flash(request, str(exc), "error")
        return redirect(back)
    ip = client_ip(request)

    if linking:
        admin_id = request.session.get("admin_id")
        admin = db.get(AdminUser, admin_id, with_for_update=True, execution_options={ALL_ACCOUNTS: True}) \
            if admin_id else None
        if admin is None:
            return redirect("/admin/login")
        other = db.scalar(select(AdminUser).where(AdminUser.google_sub == ident.sub, AdminUser.id != admin.id),
                          execution_options={ALL_ACCOUNTS: True})
        if other is not None:
            flash(request, "Esta conta Google já está ligada a outro acesso.", "error")
            return redirect(back)
        admin.google_sub, admin.google_email = ident.sub, ident.email
        log_event(db, "admin_google_linked", admin_user_id=admin.id, ip_address=ip, by="painel")
        db.commit()
        flash(request, f"Google conectado ({ident.email}). Agora você pode entrar com ele no site e no app.")
        return redirect(back)

    admin, error = google_admin(db, ident, ip)
    if admin is None and error == GOOGLE_NOT_LINKED:
        # conta Google nova: vai para o cadastro com nome e e-mail do Google já preenchidos
        request.session["google_signup"] = {"sub": ident.sub, "email": ident.email, "name": ident.name,
                                            "exp": int(time.time()) + 1800}
        flash(request, "Falta pouco: complete o cadastro para criar sua conta com o Google.")
        return redirect("/admin/signup")
    if admin is None:
        flash(request, error, "error")
        return redirect("/admin/login")
    if not admin.totp_enabled:
        complete_login(db, admin, ip)
    return _start_session(request, admin)


def _pending_2fa_admin(request: Request, db: Session) -> AdminUser | None:
    data = request.session.get("pending_2fa") or {}
    if not data or data.get("exp", 0) < time.time():
        request.session.pop("pending_2fa", None)
        return None
    admin = db.get(AdminUser, data.get("id"))
    return admin if admin and admin.is_active and admin.totp_enabled else None


@router.get("/login/2fa", response_class=HTMLResponse)
def login_2fa_page(request: Request, db: Session = Depends(get_db)):
    if _pending_2fa_admin(request, db) is None:
        return redirect("/admin/login")
    return render(request, "admin/login.html", None, error=None, step="2fa")


@router.post("/login/2fa")
def login_2fa_submit(request: Request, code: str = Form(..., max_length=12), _csrf: None = Depends(verify_csrf),
                     db: Session = Depends(get_db)):
    admin = _pending_2fa_admin(request, db)
    if admin is None:
        return redirect("/admin/login")
    ip = client_ip(request)
    if ip_blocked(db, ip) or twofa_blocked(db, admin.id, ip):
        request.session.pop("pending_2fa", None)
        return render(request, "admin/login.html", None, error="Muitas tentativas. Aguarde alguns minutos.")
    admin = db.get(AdminUser, admin.id, with_for_update=True)
    step = totp.verify(totp.load(admin.totp_secret), code, last_step=admin.totp_last_step)
    if step is None:
        register_failure(db, admin, ip, "admin_2fa_failed")
        db.commit()
        return render(request, "admin/login.html", None, error="Código inválido. Confira o aplicativo e tente de novo.",
                      step="2fa")
    admin.totp_last_step = step
    complete_login(db, admin, ip)
    login_session(request, admin)
    return redirect("/admin/")


# --------------------------------------------------------------------------- #
# Link do app: abre o painel já logado (POST /api/v1/web-session gera o link)
# --------------------------------------------------------------------------- #
APP_LINK_INVALID = ("Este link do app expirou ou já foi usado. Toque de novo no atalho do app "
                    "ou entre com seu e-mail e senha.")
APP_LINK_BLOCKED = "Não foi possível entrar por este link: o acesso ou a conta está desativado."


@router.get("/app-login")
def app_login(request: Request, t: str = "", db: Session = Depends(get_db)):
    """Usa o link (uma vez, até 60 s) e cria a sessão do painel como o login normal. O 2FA não é pedido de
    novo: o app só gera o link com um acesso que já passou por ele."""
    ip = client_ip(request)
    with tenancy.unscoped():          # quem abre pode já estar logado em outra conta neste navegador
        if app_link_blocked(db, ip):
            flash(request, "Muitas tentativas. Aguarde alguns minutos e tente novamente.", "error")
            return redirect("/admin/login")
        used = web_login.consume(db, t)
        if used is None:
            log_event(db, "app_web_session_failed", ip_address=ip, reason="invalid")
            db.commit()
            flash(request, APP_LINK_INVALID, "error")
            return redirect("/admin/login")
        admin = db.get(AdminUser, used.admin_user_id, execution_options={ALL_ACCOUNTS: True})
        account = db.get(Account, admin.account_id) if admin is not None else None
        if (admin is None or account is None or admin.account_id != used.account_id or not admin.is_active
                or (admin.locked_until and admin.locked_until > utcnow()) or not account.is_active):
            log_event(db, "app_web_session_failed", admin_user_id=used.admin_user_id, ip_address=ip,
                      reason="blocked")
            db.commit()
            request.session.clear()
            flash(request, APP_LINK_BLOCKED, "error")
            return redirect("/admin/login")
        log_event(db, "app_web_session_used", admin_user_id=admin.id, ip_address=ip, next=used.next_path)
        complete_login(db, admin, ip)          # registra o login e faz commit
        login_session(request, admin)
    return redirect(used.next_path)


# --------------------------------------------------------------------------- #
# Esqueci minha senha
# --------------------------------------------------------------------------- #
@router.get("/forgot", response_class=HTMLResponse)
def forgot_page(request: Request):
    return render(request, "admin/forgot.html", None, step="ask", sent=False)


@router.post("/forgot")
def forgot_submit(request: Request, email: str = Form(..., max_length=255), _csrf: None = Depends(verify_csrf),
                  db: Session = Depends(get_db)):
    from core import password_reset

    password_reset.request_reset(db, email, client_ip(request))
    return render(request, "admin/forgot.html", None, step="ask", sent=True)


@router.get("/reset", response_class=HTMLResponse)
def reset_page(request: Request, token: str = "", db: Session = Depends(get_db)):
    from core import password_reset

    valid = password_reset.admin_for_token(db, token) is not None
    return render(request, "admin/forgot.html", None, step="reset", token=token, valid=valid, error=None)


@router.post("/reset")
def reset_submit(request: Request, token: str = Form(..., max_length=500), password: str = Form(..., max_length=256),
                 _csrf: None = Depends(verify_csrf), db: Session = Depends(get_db)):
    from core import password_reset

    admin = password_reset.admin_for_token(db, token)
    if admin is None:
        return render(request, "admin/forgot.html", None, step="reset", token=token, valid=False, error=None)
    try:
        password_reset.apply_reset(db, admin, password, client_ip(request))
    except ValueError as exc:
        db.rollback()
        return render(request, "admin/forgot.html", None, step="reset", token=token, valid=True, error=str(exc))
    flash(request, "Senha nova criada. Entre com ela.")
    return redirect("/admin/login")


@router.post("/logout")
def logout(request: Request, _csrf: None = Depends(verify_csrf)):
    request.session.clear()
    return redirect("/admin/login")
