"""Link do app para abrir o painel já logado (POST /api/v1/web-session → GET /admin/app-login?t=...).

- O token aparece só uma vez (na resposta da API); no banco fica o SHA-256 dele.
- Vale 60 segundos e uma única vez: o uso marca `used_at` numa única instrução (UPDATE ... RETURNING),
  então dois cliques ao mesmo tempo não abrem duas sessões.
- O link sempre entra no acesso (e na conta) de quem pediu: não dá para usar o link de uma conta em outra.
- `next` só aceita caminhos do próprio painel (/admin ou /admin/...): nada de outro site.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from core.audit import utcnow
from core.tenancy import ALL_ACCOUNTS
from models import WebLoginToken

PREFIX = "wl_"
TTL = timedelta(seconds=60)
MAX_NEXT = 500
_SAFE_NEXT = re.compile(r"^/admin(?:/[^\s\\]*)?(?:\?[^\s\\#]*)?$")


@dataclass(frozen=True)
class UsedLink:
    admin_user_id: int
    account_id: int
    next_path: str


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def valid_next(path: str | None) -> bool:
    """Só caminhos do painel: "/admin" ou "/admin/..." (com ou sem ?consulta). Sem "//", sem "\\",
    sem esquema/host, sem espaços/quebras de linha nem caracteres de controle, sem "..".
    """
    if not isinstance(path, str) or not path or len(path) > MAX_NEXT:
        return False
    if "//" in path or "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        return False
    if any(seg in ("..", ".") for seg in path.split("?", 1)[0].split("/")):
        return False
    return bool(_SAFE_NEXT.match(path))


def issue(session: Session, *, admin_user_id: int, account_id: int, next_path: str,
          ip: str | None) -> tuple[str, WebLoginToken]:
    """Cria o link (sem commit). Aproveita para apagar links velhos (mais de 1 dia)."""
    now = utcnow()
    session.execute(delete(WebLoginToken).where(WebLoginToken.expires_at < now - timedelta(days=1))
                    .execution_options(**{ALL_ACCOUNTS: True}))
    token = PREFIX + secrets.token_urlsafe(32)
    row = WebLoginToken(account_id=account_id, admin_user_id=admin_user_id, token_hash=_hash(token),
                        next_path=next_path, expires_at=now + TTL, ip=ip)
    session.add(row)
    session.flush()
    return token, row


def consume(session: Session, token: str) -> UsedLink | None:
    """Usa o link: válido, dentro do prazo e ainda não usado. Marca como usado (sem commit)."""
    if not token or not token.startswith(PREFIX) or len(token) > 100:
        return None
    now = utcnow()
    stmt = (update(WebLoginToken)
            .where(WebLoginToken.token_hash == _hash(token), WebLoginToken.used_at.is_(None),
                   WebLoginToken.expires_at > now)
            .values(used_at=now)
            .returning(WebLoginToken.admin_user_id, WebLoginToken.account_id, WebLoginToken.next_path)
            .execution_options(**{ALL_ACCOUNTS: True}))
    row = session.execute(stmt).first()
    return UsedLink(*row) if row else None
