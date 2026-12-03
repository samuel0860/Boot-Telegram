"""Push do app pelo Firebase Cloud Messaging (FCM HTTP v1). Grátis e DORMENTE por padrão.

Liga quando FIREBASE_CREDENTIALS_FILE aponta para o JSON da conta de serviço. Sem ele, todo envio vira
no-op silencioso e o resto do sistema (alertas do Telegram, painel, app) segue igual.

- O token do aparelho (do firebase_messaging) fica no próprio acesso do app (`api_tokens.push_token`):
  sair do app, encerrar o aparelho ou expirar o acesso para de receber. Um token só pertence a um aparelho.
- O token OAuth2 do Google é gerado aqui (JWT RS256 com a lib `cryptography`), sem dependência nova.
- Falha de rede ou do FCM nunca levanta erro para quem chamou (os bots seguem); token que o FCM diz
  não existir mais (UNREGISTERED/INVALID_ARGUMENT/NOT_FOUND) é apagado.
- Nada sensível nos textos: só o aviso curto e a rota da tela do app a abrir.
"""
from __future__ import annotations

import base64
import html
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from config import settings
from core import tenancy
from core.audit import utcnow
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import AdminUser, ApiToken

logger = logging.getLogger("push")

SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105 — endereço público, não é senha
FCM_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
PLATFORMS = ("android", "ios")
GONE = {"UNREGISTERED", "INVALID_ARGUMENT", "NOT_FOUND"}   # o FCM não conhece mais esse token
MAX_BODY = 180

# Troque nos testes por um httpx.Client com MockTransport (a rede nunca é chamada).
def _default_client() -> httpx.Client:
    return httpx.Client(timeout=10)


client_factory: Callable[[], httpx.Client] = _default_client


@dataclass(frozen=True)
class Credentials:
    project_id: str
    client_email: str
    private_key: str
    token_uri: str


_cred_cache: dict[str, tuple[float, Credentials | None]] = {}
_token_cache: dict[str, tuple[float, str]] = {}


def credentials() -> Credentials | None:
    """Lê o JSON da conta de serviço (em cache por arquivo). None = push desligado ou arquivo inválido."""
    path = (settings.firebase_credentials_file or "").strip()
    if not path:
        return None
    try:
        mtime = Path(path).stat().st_mtime
    except OSError:
        logger.warning("FIREBASE_CREDENTIALS_FILE não encontrado: o push segue desligado")
        return None
    cached = _cred_cache.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        cred = Credentials(data["project_id"], data["client_email"], data["private_key"],
                           data.get("token_uri") or DEFAULT_TOKEN_URI)
    except (OSError, ValueError, KeyError):
        logger.warning("FIREBASE_CREDENTIALS_FILE inválido: o push segue desligado")
        cred = None
    _cred_cache[path] = (mtime, cred)
    return cred


def enabled() -> bool:
    return credentials() is not None


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _assertion(cred: Credentials, now: float) -> str:
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64(json.dumps({"iss": cred.client_email, "scope": SCOPE, "aud": cred.token_uri,
                              "iat": int(now), "exp": int(now) + 3600}).encode())
    key = serialization.load_pem_private_key(cred.private_key.encode(), password=None)
    sig = key.sign(f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{claims}.{_b64(sig)}"


def access_token(client: httpx.Client, cred: Credentials) -> str | None:
    now = time.time()
    cached = _token_cache.get(cred.client_email)
    if cached and cached[0] > now + 60:
        return cached[1]
    resp = client.post(cred.token_uri, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                              "assertion": _assertion(cred, now)})
    if resp.status_code != 200:
        logger.warning("FCM: o Google recusou a conta de serviço (%s)", resp.status_code)
        return None
    body = resp.json()
    token = body.get("access_token")
    if token:
        _token_cache[cred.client_email] = (now + int(body.get("expires_in", 3600)), token)
    return token


def _clean(text: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", "", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= MAX_BODY else text[:MAX_BODY - 1].rstrip() + "…"


def send(token: str, title: str, body: str, data: dict[str, str] | None = None,
         client: httpx.Client | None = None) -> str:
    """Envia a um aparelho. Devolve "ok", "invalid" (apague o token), "off" (sem credencial) ou "error"."""
    cred = credentials()
    if cred is None:
        return "off"
    own = client is None
    client = client or client_factory()
    try:
        bearer = access_token(client, cred)
        if bearer is None:
            return "error"
        message = {"token": token, "notification": {"title": title[:60], "body": _clean(body)},
                   "data": {k: str(v) for k, v in (data or {}).items()},
                   "android": {"priority": "HIGH"}, "apns": {"headers": {"apns-priority": "10"}}}
        resp = client.post(FCM_URL.format(project=cred.project_id), json={"message": message},
                           headers={"Authorization": f"Bearer {bearer}"})
        if resp.status_code == 200:
            return "ok"
        if resp.status_code == 401:
            _token_cache.pop(cred.client_email, None)
        status = ""
        try:
            error = resp.json().get("error", {})
            status = str(error.get("status", ""))
            for detail in error.get("details", []):
                if detail.get("errorCode"):
                    status = str(detail["errorCode"])
        except ValueError:
            pass
        if resp.status_code in (400, 404) and status in GONE:
            return "invalid"
        logger.warning("FCM: envio recusado (%s %s)", resp.status_code, status)
        return "error"
    except Exception:  # noqa: BLE001 — rede/credencial nunca derruba o bot
        logger.warning("FCM: falha ao enviar", exc_info=True)
        return "error"
    finally:
        if own:
            client.close()


# --------------------------------------------------------------------------- #
# Registro do token do aparelho
# --------------------------------------------------------------------------- #
def register(session: Session, api_token_id: int, token: str, platform: str) -> None:
    """Guarda o token no acesso do aparelho. Se o mesmo token estava em outro acesso/conta, ele sai de lá."""
    session.execute(update(ApiToken).where(ApiToken.push_token == token, ApiToken.id != api_token_id)
                    .values(push_token=None, push_platform=None).execution_options(**{ALL_ACCOUNTS: True}))
    session.execute(update(ApiToken).where(ApiToken.id == api_token_id)
                    .values(push_token=token, push_platform=platform).execution_options(**{ALL_ACCOUNTS: True}))


def unregister(session: Session, admin_id: int, token: str) -> None:
    session.execute(update(ApiToken).where(ApiToken.push_token == token, ApiToken.admin_user_id == admin_id)
                    .values(push_token=None, push_platform=None).execution_options(**{ALL_ACCOUNTS: True}))


def _targets(session: Session, account_id: int, only_superusers: bool = False,
             admin_id: int | None = None) -> list[tuple[int, str]]:
    stmt = (select(ApiToken.id, ApiToken.push_token).join(AdminUser, AdminUser.id == ApiToken.admin_user_id)
            .where(ApiToken.account_id == account_id, ApiToken.push_token.is_not(None),
                   ApiToken.revoked_at.is_(None), ApiToken.expires_at > utcnow()))
    if only_superusers:
        stmt = stmt.where(AdminUser.is_superuser.is_(True))
    if admin_id is not None:
        stmt = stmt.where(ApiToken.admin_user_id == admin_id)
    return [(i, t) for i, t in session.execute(stmt, execution_options={ALL_ACCOUNTS: True})]


def notify_account(account_id: int, title: str, body: str, type_: str, route: str = "/home", *,
                   only_superusers: bool = False, admin_id: int | None = None) -> int:
    """Manda o aviso aos aparelhos da conta (ou de um administrador). Devolve quantos foram aceitos. Nunca levanta."""
    try:
        if not enabled():
            return 0
        with tenancy.unscoped(), session_scope() as session:
            targets = _targets(session, account_id, only_superusers, admin_id)
        if not targets:
            return 0
        sent, gone = 0, []
        with client_factory() as client:
            for row_id, token in targets:
                result = send(token, title, body, {"type": type_, "route": route}, client)
                if result == "ok":
                    sent += 1
                elif result == "invalid":
                    gone.append(row_id)
        if gone:
            with tenancy.unscoped(), session_scope() as session:
                session.execute(update(ApiToken).where(ApiToken.id.in_(gone))
                                .values(push_token=None, push_platform=None).execution_options(**{ALL_ACCOUNTS: True}))
        return sent
    except Exception:  # noqa: BLE001
        logger.warning("Push: falha ao avisar a conta %s", account_id, exc_info=True)
        return 0


def route_for(scope: str) -> tuple[str, str]:
    """(tipo, rota do app) de um escopo do alert_service: "offers:3" abre o bot 3."""
    kind, _, ident = scope.partition(":")
    if kind == "offers" and ident.isdigit():
        return "offers", f"/bots/{ident}"
    return kind or "alert", "/home"


def notify_alerts(messages: list[str], account_id: int, scope: str, *, only_superusers: bool = False) -> int:
    """Espelha no push os alertas que o alert_service acabou de liberar (mesmo cooldown do Telegram)."""
    if not messages or not enabled():
        return 0
    kind, route = route_for(scope)
    title = settings.app_name or "Achadinho Pro"
    return sum(notify_account(account_id, title, msg, kind, route, only_superusers=only_superusers)
               for msg in messages)
