"""Autenticação do painel: hash Argon2id, sessão, CSRF e bloqueio por tentativas."""
from __future__ import annotations

import secrets
from datetime import timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Depends, Form, HTTPException, Request
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from config import settings
from core import tenancy
from core.audit import log_event, utcnow
from core.tenancy import ALL_ACCOUNTS
from database import get_db
from models import AccessLog, Account, AdminUser

_hasher = PasswordHasher()  # Argon2id com parâmetros recomendados
# Hash fixo usado quando o usuário não existe (tempo de resposta uniforme).
_DUMMY_HASH = _hasher.hash(secrets.token_hex(16))

MIN_PASSWORD_LENGTH = 10
# Limites de tentativas (janela = ADMIN_LOCKOUT_MINUTES):
# - por IP, qualquer usuário: barra força bruta vinda de um mesmo endereço;
# - por usuário + IP: o bloqueio vale só para o IP que errou, então um atacante
#   não consegue trancar o administrador legítimo errando a senha de propósito;
# - por conta, alto: só dispara em ataque distribuído (muitos IPs).
IP_MAX_FAILURES = 20
ACCOUNT_MAX_FAILURES = 50
# 2FA (só chega aqui quem já acertou a senha): poucas tentativas por IP e um teto por conta (todos os IPs),
# porque o código tem só 6 dígitos.
TWOFA_MAX_PER_IP = 5
TWOFA_MAX_PER_ACCOUNT = 15
# Link do app (/admin/app-login): tentativas com link inválido por IP
APP_LINK_MAX_FAILURES = 20
FAILED_ACTIONS = ("admin_login_failed", "admin_2fa_failed")


class NotAuthenticated(Exception):
    pass


class SignupIncomplete(Exception):
    """Cliente ainda não completou o cadastro / não aceitou os termos em vigor (vai para /admin/welcome)."""


def hash_password(password: str) -> str:
    validate_password_strength(password)
    return _hasher.hash(password)


def validate_password_strength(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"A senha deve ter pelo menos {MIN_PASSWORD_LENGTH} caracteres.")
    if password.isdigit() or password.isalpha():
        raise ValueError("A senha deve misturar letras e números/símbolos.")


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _recent_failures(session: Session, ip: str | None, admin_id: int | None = None) -> int:
    if not ip:
        return 0
    since = utcnow() - timedelta(minutes=settings.admin_lockout_minutes)
    cond = [AccessLog.action.in_(FAILED_ACTIONS), AccessLog.ip_address == ip, AccessLog.created_at > since]
    if admin_id is not None:
        cond.append(AccessLog.admin_user_id == admin_id)
    return session.scalar(select(func.count(AccessLog.id)).where(and_(*cond))) or 0


def ip_blocked(session: Session, ip: str | None) -> bool:
    return _recent_failures(session, ip) >= IP_MAX_FAILURES


def _count_logs(session: Session, actions: tuple[str, ...], *, ip: str | None = None,
                admin_id: int | None = None, username: str | None = None) -> int:
    since = utcnow() - timedelta(minutes=settings.admin_lockout_minutes)
    cond = [AccessLog.action.in_(actions), AccessLog.created_at > since]
    if ip is not None:
        cond.append(AccessLog.ip_address == ip)
    if admin_id is not None:
        cond.append(AccessLog.admin_user_id == admin_id)
    if username is not None:
        cond.append(AccessLog.details["username"].astext == username)
    return session.scalar(select(func.count(AccessLog.id)).where(and_(*cond))) or 0


def name_blocked(session: Session, ip: str | None, username: str) -> bool:
    """Muitos erros para este nome digitado a partir deste IP. Vale para nomes que existem e que não existem,
    para a resposta não revelar quem tem conta."""
    if not ip:
        return False
    return _count_logs(session, ("admin_login_failed",), ip=ip, username=username[:64]) >= settings.admin_max_failed_logins


def twofa_blocked(session: Session, admin_id: int, ip: str | None) -> bool:
    """Código do autenticador: bloqueia por IP e, em ataque distribuído, por conta."""
    if ip and _count_logs(session, ("admin_2fa_failed",), ip=ip, admin_id=admin_id) >= TWOFA_MAX_PER_IP:
        return True
    return _count_logs(session, ("admin_2fa_failed",), admin_id=admin_id) >= TWOFA_MAX_PER_ACCOUNT


def app_link_blocked(session: Session, ip: str | None) -> bool:
    if not ip:
        return False
    return _count_logs(session, ("app_web_session_failed",), ip=ip) >= APP_LINK_MAX_FAILURES


def register_failure(session: Session, admin: AdminUser | None, ip: str | None, action: str, **details) -> None:
    now = utcnow()
    if admin is not None:
        admin.failed_login_attempts += 1
        if admin.failed_login_attempts >= ACCOUNT_MAX_FAILURES:
            admin.locked_until = now + timedelta(minutes=settings.admin_lockout_minutes)
            admin.failed_login_attempts = 0
    log_event(session, action, admin_user_id=admin.id if admin else None, ip_address=ip, **details)


TOO_MANY = "Muitas tentativas. Aguarde alguns minutos e tente novamente."
INVALID_LOGIN = "E-mail ou senha inválidos."


def authenticate(session: Session, username: str, password: str, ip: str | None) -> tuple[AdminUser | None, str | None]:
    """Confere usuário e senha. Retorna (admin, erro).

    Se o admin tiver verificação em duas etapas, o login só termina em complete_login()
    depois do código do aplicativo autenticador.
    """
    username = username.strip().lower()
    if ip_blocked(session, ip) or name_blocked(session, ip, username):
        return None, TOO_MANY
    # entra com o e-mail (clientes) ou com o nome de usuário (acessos antigos, ex.: "admin")
    admin = session.scalar(
        select(AdminUser).where(func.lower(AdminUser.username) == username).with_for_update()
    ) or session.scalar(
        select(AdminUser).where(func.lower(AdminUser.email) == username).with_for_update()
    )
    if admin is None:
        verify_password(_DUMMY_HASH, password)
        register_failure(session, None, ip, "admin_login_failed", username=username[:64])
        session.commit()
        return None, INVALID_LOGIN

    now = utcnow()
    if admin.locked_until and admin.locked_until > now:
        session.commit()
        return None, TOO_MANY       # mesma resposta de qualquer bloqueio: não revela que a conta existe
    if not admin.is_active or not verify_password(admin.password_hash, password):
        register_failure(session, admin, ip, "admin_login_failed", username=username[:64])
        session.commit()
        return None, INVALID_LOGIN

    account = session.get(Account, admin.account_id)
    if account is None or not account.is_active:
        session.commit()
        return None, ("Esta conta está suspensa ou cancelada. Verifique a sua assinatura "
                      "(ou fale com o suporte).")

    if _hasher.check_needs_rehash(admin.password_hash):
        admin.password_hash = _hasher.hash(password)
    if admin.totp_enabled:
        session.commit()
        return admin, None
    complete_login(session, admin, ip)
    return admin, None


GOOGLE_NOT_LINKED = ("Esta conta Google ainda não tem acesso. Crie sua conta grátis ou, se já tem uma, entre com "
                     "usuário e senha e conecte o Google em Minha conta.")


def google_admin(session: Session, ident, ip: str | None) -> tuple[AdminUser | None, str | None]:
    """Administrador da conta Google (já conferida). Procura pelo identificador do Google; se ainda não
    houver vínculo, aceita o administrador com o MESMO e-mail (verificado pelo Google) e vincula.
    Como no login por senha, o 2FA (se ligado) ainda é pedido depois."""
    return _social_admin(session, ident, ip, "google", GOOGLE_NOT_LINKED)


APPLE_NOT_LINKED = ("Esta conta Apple ainda não tem acesso. Crie sua conta grátis com a Apple ou, se já tem uma, "
                    "entre com seu e-mail e senha.")


def apple_admin(session: Session, ident, ip: str | None) -> tuple[AdminUser | None, str | None]:
    """Igual ao google_admin, com o identificador da Apple (apple_sub). O vínculo pelo e-mail só acontece
    quando a Apple informa o e-mail e ele é igual ao do acesso (o relay privado da Apple não casa)."""
    return _social_admin(session, ident, ip, "apple", APPLE_NOT_LINKED)


def _social_admin(session: Session, ident, ip: str | None, provider: str,
                  not_linked: str) -> tuple[AdminUser | None, str | None]:
    if ip_blocked(session, ip):
        return None, TOO_MANY
    opts = {ALL_ACCOUNTS: True}
    sub_col = getattr(AdminUser, f"{provider}_sub")
    admin = session.scalar(select(AdminUser).where(sub_col == ident.sub).with_for_update(), execution_options=opts)
    if admin is None and ident.email:
        admin = session.scalar(
            select(AdminUser).where(func.lower(AdminUser.email) == ident.email.lower(), sub_col.is_(None))
            .with_for_update(), execution_options=opts)
        if admin is not None:
            setattr(admin, f"{provider}_sub", ident.sub)
            setattr(admin, f"{provider}_email", ident.email)
            log_event(session, f"admin_{provider}_linked", admin_user_id=admin.id, ip_address=ip, by="email")
    if admin is None:
        log_event(session, "admin_login_failed", ip_address=ip, method=provider, email=(ident.email or "")[:120])
        session.commit()
        return None, not_linked
    if not admin.is_active or (admin.locked_until and admin.locked_until > utcnow()):
        session.commit()
        return None, "Este acesso está desativado ou bloqueado no momento."
    account = session.get(Account, admin.account_id)
    if account is None or not account.is_active:
        session.commit()
        return None, ("Esta conta está suspensa ou cancelada. Verifique a sua assinatura "
                      "(ou fale com o suporte).")
    session.commit()
    return admin, None


def complete_login(session: Session, admin: AdminUser, ip: str | None) -> None:
    admin.failed_login_attempts = 0
    admin.locked_until = None
    admin.last_login_at = utcnow()
    log_event(session, "admin_login", admin_user_id=admin.id, ip_address=ip, two_factor=admin.totp_enabled)
    session.commit()


def login_session(request: Request, admin: AdminUser) -> None:
    request.session.clear()
    request.session["admin_id"] = admin.id
    request.session["account_id"] = admin.account_id
    request.session["csrf"] = secrets.token_urlsafe(32)


def get_csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def verify_csrf(request: Request, csrf_token: str = Form("")) -> None:
    expected = request.session.get("csrf")
    if not expected or not secrets.compare_digest(expected, csrf_token):
        raise HTTPException(status_code=403, detail="Token CSRF inválido. Recarregue a página.")


def authenticated_admin(request: Request, db: Session = Depends(get_db)) -> AdminUser:
    """Administrador logado. A sessão guarda também a conta (cliente) em uso: o middleware
    aplica o filtro dessa conta em todas as consultas (core/tenancy.py)."""
    admin_id = request.session.get("admin_id")
    account_id = request.session.get("account_id")
    if not admin_id:
        raise NotAuthenticated()
    if not account_id:        # sessão de antes das contas: pede login de novo
        request.session.clear()
        raise NotAuthenticated()
    admin = db.get(AdminUser, admin_id, execution_options={ALL_ACCOUNTS: True})
    if admin is None or not admin.is_active:
        request.session.clear()
        raise NotAuthenticated()
    own = db.get(Account, admin.account_id)
    if own is None or not own.is_active:
        request.session.clear()
        raise NotAuthenticated()
    if account_id != admin.account_id:
        # só a equipe da plataforma pode "entrar" na conta de um cliente (suporte)
        if not own.is_platform or db.get(Account, account_id) is None:
            request.session.clear()
            raise NotAuthenticated()
    if tenancy.current_account_id() != account_id:
        raise NotAuthenticated()   # o filtro de conta não está ativo nesta requisição: não arrisca
    return admin


def current_admin(admin: AdminUser = Depends(authenticated_admin), db: Session = Depends(get_db)) -> AdminUser:
    """Administrador logado E com o cadastro completo (LGPD: dados mínimos + aceite dos termos)."""
    from core import lgpd

    if lgpd.missing(admin, db.get(Account, admin.account_id)):
        raise SignupIncomplete()
    return admin


def require_superuser(admin: AdminUser = Depends(current_admin)) -> AdminUser:
    if not admin.is_superuser:
        raise HTTPException(status_code=403, detail="Permissão insuficiente.")
    return admin
