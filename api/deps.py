"""Autenticação da API: `Authorization: Bearer ap_...` (um token por aparelho).

Sem cookie e sem CSRF: o token vai no cabeçalho, então outro site não consegue usá-lo.
A conta (cliente) do token vira a "conta da vez" (core/tenancy.py) antes do endpoint rodar:
todas as consultas ficam filtradas por ela.
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.concurrency import run_in_threadpool

from core import api_tokens, tenancy
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import Account, AdminUser

_bearer = HTTPBearer(auto_error=False)
EXPIRED = "Sua sessão no app expirou ou foi encerrada. Entre de novo."


@dataclass(frozen=True)
class ApiUser:
    admin_id: int
    account_id: int
    token_id: int
    is_superuser: bool
    signup_missing: tuple[str, ...] = ()


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _lookup(token: str, ip: str | None) -> ApiUser | None:
    with tenancy.unscoped(), session_scope() as s:
        row = api_tokens.resolve(s, token, ip)
        if row is None:
            return None
        admin = s.get(AdminUser, row.admin_user_id, execution_options={ALL_ACCOUNTS: True})
        account = s.get(Account, row.account_id)
        if admin is None or not admin.is_active or account is None or not account.is_active \
                or admin.account_id != row.account_id:
            return None
        from core import lgpd

        return ApiUser(admin.id, admin.account_id, row.id, admin.is_superuser, tuple(lgpd.missing(admin, account)))


def unauthorized(detail: str = EXPIRED, code: str = "unauthorized") -> HTTPException:
    return HTTPException(401, detail={"message": detail, "code": code}, headers={"WWW-Authenticate": "Bearer"})


async def api_user_any(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> ApiUser:
    if creds is None or creds.scheme.lower() != "bearer":
        raise unauthorized("Faça login no app.")
    user = await run_in_threadpool(_lookup, creds.credentials, client_ip(request))
    if user is None:
        raise unauthorized()
    # vale para o resto desta requisição (o endpoint roda numa thread com uma cópia deste contexto)
    tenancy.set_account(user.account_id)
    return user


def api_user(user: ApiUser = Depends(api_user_any)) -> ApiUser:
    """Usuário com o cadastro completo (LGPD). Se faltar algo, o app mostra a tela de cadastro (POST /signup)."""
    if user.signup_missing:
        raise HTTPException(403, detail={"message": "Complete seu cadastro para continuar.", "code": "signup_required",
                                         "missing": list(user.signup_missing)})
    return user


def api_superuser(user: ApiUser = Depends(api_user)) -> ApiUser:
    if not user.is_superuser:
        raise HTTPException(403, detail={"message": "Só o administrador principal pode fazer isso.",
                                         "code": "forbidden"})
    return user
