"""Entrar com Google: confere o id_token (JWT assinado pelo Google) sem biblioteca extra.

- Site: fluxo OAuth com redirecionamento (auth_url -> callback -> exchange_code -> verify_id_token).
- App Flutter: o google_sign_in devolve o id_token, o app manda para /api/v1/auth/google e o servidor
  confere aqui (assinatura RS256 com as chaves públicas do Google, emissor, público, validade e e-mail
  verificado).
"""
from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - endereço, não senha
CERTS_URL = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = {"accounts.google.com", "https://accounts.google.com"}
CLOCK_SKEW = 60
KEYS_TTL = 3600

# Para os testes trocarem a rede por uma resposta fixa
transport: httpx.BaseTransport | None = None
_keys_cache: dict = {"at": 0.0, "keys": {}}


class GoogleAuthError(Exception):
    pass


@dataclass
class GoogleIdentity:
    sub: str
    email: str
    name: str = ""
    picture: str = ""


def auth_url(client_id: str, redirect_uri: str, state: str, nonce: str) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": "openid email profile", "state": state, "nonce": nonce, "prompt": "select_account",
    })


def _client() -> httpx.Client:
    return httpx.Client(timeout=10, transport=transport)


def exchange_code(code: str, client_id: str, client_secret: str, redirect_uri: str) -> str:
    """Troca o código do redirecionamento pelo id_token."""
    try:
        with _client() as c:
            r = c.post(TOKEN_URL, data={"code": code, "client_id": client_id, "client_secret": client_secret,
                                        "redirect_uri": redirect_uri, "grant_type": "authorization_code"})
    except httpx.HTTPError as exc:
        raise GoogleAuthError("Não consegui falar com o Google. Tente de novo.") from exc
    if r.status_code != 200 or "id_token" not in r.json():
        raise GoogleAuthError("O Google recusou o login. Tente de novo.")
    return r.json()["id_token"]


def _b64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _public_keys(force: bool = False) -> dict:
    if not force and _keys_cache["keys"] and time.time() - _keys_cache["at"] < KEYS_TTL:
        return _keys_cache["keys"]
    try:
        with _client() as c:
            r = c.get(CERTS_URL)
            r.raise_for_status()
            jwks = r.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise GoogleAuthError("Não consegui conferir o login do Google agora. Tente de novo.") from exc
    keys = {}
    for k in jwks.get("keys", []):
        if k.get("kty") == "RSA" and k.get("kid"):
            n = int.from_bytes(_b64(k["n"]), "big")
            e = int.from_bytes(_b64(k["e"]), "big")
            keys[k["kid"]] = rsa.RSAPublicNumbers(e, n).public_key()
    _keys_cache.update(at=time.time(), keys=keys)
    return keys


def verify_id_token(token: str, audiences: frozenset[str] | set[str], nonce: str | None = None,
                    now: float | None = None) -> GoogleIdentity:
    invalid = GoogleAuthError("Login do Google inválido. Tente de novo.")
    try:
        head_b64, body_b64, sig_b64 = token.split(".")
        header = json.loads(_b64(head_b64))
        claims = json.loads(_b64(body_b64))
        signature = _b64(sig_b64)
    except (ValueError, TypeError) as exc:
        raise invalid from exc
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise invalid
    keys = _public_keys()
    key = keys.get(header["kid"]) or _public_keys(force=True).get(header["kid"])
    if key is None:
        raise invalid
    try:
        key.verify(signature, f"{head_b64}.{body_b64}".encode(), padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise invalid from exc

    now = time.time() if now is None else now
    if claims.get("iss") not in ISSUERS or claims.get("aud") not in audiences:
        raise invalid
    if float(claims.get("exp", 0)) < now - CLOCK_SKEW or float(claims.get("iat", now)) > now + CLOCK_SKEW:
        raise GoogleAuthError("O login do Google expirou. Tente de novo.")
    if nonce is not None and claims.get("nonce") != nonce:
        raise invalid
    if not claims.get("sub") or not claims.get("email"):
        raise invalid
    if claims.get("email_verified") not in (True, "true"):
        raise GoogleAuthError("Este e-mail do Google ainda não foi verificado.")
    return GoogleIdentity(sub=str(claims["sub"]), email=str(claims["email"]).lower(),
                          name=claims.get("name", ""), picture=claims.get("picture", ""))
