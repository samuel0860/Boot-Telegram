"""Esqueci minha senha: link por e-mail válido por 1 hora e de uso único.

O link carrega um token assinado (SECRET_KEY) com o id do acesso e uma "impressão" da senha atual:
trocou a senha, o link antigo deixa de valer. Nada é gravado no banco além do registro de auditoria.
"""
from __future__ import annotations

import hashlib
from datetime import timedelta

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from config import settings
from core import api_tokens, mailer
from core.audit import log_event, utcnow
from core.tenancy import ALL_ACCOUNTS
from models import AccessLog, AdminUser

MAX_AGE = 3600
MAX_PER_IP_HOUR = 5
MAX_PER_ACCOUNT_HOUR = 3
OPTS = {ALL_ACCOUNTS: True}


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt="password-reset")


def _fingerprint(admin: AdminUser) -> str:
    return hashlib.sha256(admin.password_hash.encode()).hexdigest()[:16]


def make_token(admin: AdminUser) -> str:
    return _serializer().dumps({"u": admin.id, "f": _fingerprint(admin)})


def admin_for_token(session: Session, token: str) -> AdminUser | None:
    try:
        data = _serializer().loads(token, max_age=MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    admin = session.get(AdminUser, data.get("u"), execution_options=OPTS) if isinstance(data, dict) else None
    if admin is None or not admin.is_active or data.get("f") != _fingerprint(admin):
        return None
    return admin


def request_reset(session: Session, email: str, ip: str | None) -> None:
    """Manda o link se o e-mail existir. Responde igual nos dois casos (não revela quem tem conta)."""
    email = email.strip().lower()
    since = utcnow() - timedelta(hours=1)
    if ip and (session.scalar(select(func.count(AccessLog.id)).where(
            AccessLog.action == "password_reset_requested", AccessLog.ip_address == ip,
            AccessLog.created_at > since), execution_options=OPTS) or 0) >= MAX_PER_IP_HOUR:
        return
    admin = session.scalar(select(AdminUser).where(
        (func.lower(AdminUser.email) == email) | (func.lower(AdminUser.username) == email)), execution_options=OPTS)
    if admin is not None and (session.scalar(select(func.count(AccessLog.id)).where(
            AccessLog.action == "password_reset_requested", AccessLog.admin_user_id == admin.id,
            AccessLog.created_at > since), execution_options=OPTS) or 0) >= MAX_PER_ACCOUNT_HOUR:
        return          # evita encher a caixa de e-mail de alguém; a resposta continua igual
    log_event(session, "password_reset_requested", admin_user_id=admin.id if admin else None, ip_address=ip)
    session.commit()
    to = admin.email if admin else None
    if admin is None or not admin.is_active or not to:
        return
    link = f"{settings.public_base_url}/admin/reset?token={make_token(admin)}"
    mailer.send(to, f"Criar uma nova senha · {settings.app_name}", "Vamos criar uma nova senha",
                ["Recebemos um pedido para trocar a senha da sua conta.",
                 "O link vale por <b>1 hora</b> e só pode ser usado uma vez. Se não foi você, ignore este e-mail: "
                 "sua senha continua a mesma."],
                ("Criar nova senha", link))


def apply_reset(session: Session, admin: AdminUser, new_password: str, ip: str | None) -> None:
    from admin.auth import hash_password

    admin.password_hash = hash_password(new_password)   # ValueError se a senha for fraca
    admin.failed_login_attempts = 0
    admin.locked_until = None
    ended = api_tokens.revoke(session, admin.id)
    log_event(session, "password_reset_done", admin_user_id=admin.id, ip_address=ip, app_sessions_ended=ended)
    session.commit()
