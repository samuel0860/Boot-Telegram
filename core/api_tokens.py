"""Acessos do app (um token por aparelho).

O token só aparece uma vez (na resposta do login); no banco fica o SHA-256 dele. Cada acesso vale
API_TOKEN_DAYS dias desde o último uso e pode ser encerrado pelo painel (Minha conta) ou pelo app.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from config import settings
from core.audit import utcnow
from core.tenancy import ALL_ACCOUNTS
from models import AdminUser, ApiToken

PREFIX = "ap_"
TOUCH_EVERY = timedelta(minutes=5)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue(session: Session, admin: AdminUser, device: str, method: str, ip: str | None) -> tuple[str, ApiToken]:
    token = PREFIX + secrets.token_urlsafe(32)
    now = utcnow()
    row = ApiToken(account_id=admin.account_id, admin_user_id=admin.id, token_hash=_hash(token),
                   device=(device or "Aplicativo").strip()[:120] or "Aplicativo", method=method,
                   last_used_at=now, last_ip=ip, expires_at=now + timedelta(days=settings.api_token_days))
    session.add(row)
    session.flush()
    return token, row


def resolve(session: Session, token: str, ip: str | None) -> ApiToken | None:
    """Token válido (não expirado nem encerrado) — renova a validade a cada uso."""
    if not token.startswith(PREFIX) or len(token) > 100:
        return None
    row = session.scalar(select(ApiToken).where(ApiToken.token_hash == _hash(token)),
                         execution_options={ALL_ACCOUNTS: True})
    now = utcnow()
    if row is None or row.revoked_at is not None or row.expires_at <= now:
        return None
    if row.last_used_at is None or now - row.last_used_at > TOUCH_EVERY or row.last_ip != ip:
        row.last_used_at, row.last_ip = now, ip
        row.expires_at = now + timedelta(days=settings.api_token_days)
    return row


def for_admin(session: Session, admin_id: int) -> list[ApiToken]:
    now = utcnow()
    return list(session.scalars(
        select(ApiToken).where(ApiToken.admin_user_id == admin_id, ApiToken.revoked_at.is_(None),
                               ApiToken.expires_at > now).order_by(ApiToken.last_used_at.desc().nulls_last()),
        execution_options={ALL_ACCOUNTS: True}))


def revoke(session: Session, admin_id: int, token_id: int | None = None) -> int:
    """Encerra um acesso (ou todos os do administrador, se token_id for None)."""
    stmt = update(ApiToken).where(ApiToken.admin_user_id == admin_id, ApiToken.revoked_at.is_(None))
    if token_id is not None:
        stmt = stmt.where(ApiToken.id == token_id)
    result = session.execute(stmt.values(revoked_at=utcnow(), push_token=None, push_platform=None).execution_options(**{ALL_ACCOUNTS: True}))
    return result.rowcount or 0
