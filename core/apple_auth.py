"""Entrar com Apple (app iOS): confere o identity_token (JWT assinado pela Apple) sem biblioteca extra.

O app (pacote sign_in_with_apple) devolve o identityToken; o app manda para /api/v1/auth/apple e o
servidor confere aqui, do mesmo jeito que core/google_auth.py faz com o Google: assinatura RS256 com as
chaves públicas da Apple (com cache), emissor, público (APPLE_CLIENT_IDS), validade e e-mail verificado.

O e-mail pode ser o "relay" privado da Apple (…@privaterelay.appleid.com): ele é aceito.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from core.google_auth import _b64

KEYS_URL = "https://appleid.apple.com/auth/keys"
ISSUER = "https://appleid.apple.com"
CLOCK_SKEW = 60
KEYS_TTL = 3600

# Para os testes trocarem a rede por uma resposta fixa
transport: httpx.BaseTransport | None = None
_keys_cache: dict = {"at": 0.0, "keys": {}}


class AppleAuthError(Exception):
    pass


@dataclass
class AppleIdentity:
    sub: str
    email: str = ""          # pode vir vazio (a Apple nem sempre manda); o vínculo é pelo sub
    private_email: bool = False
    name: str = ""


def _public_keys(force: bool = False) -> dict:
    if not force and _keys_cache["keys"] and time.time() - _keys_cache["at"] < KEYS_TTL:
        return _keys_cache["keys"]
    try:
        with httpx.Client(timeout=10, transport=transport) as c:
            r = c.get(KEYS_URL)
            r.raise_for_status()
            jwks = r.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise AppleAuthError("Não consegui conferir o login da Apple agora. Tente de novo.") from exc
    keys = {}
    for k in jwks.get("keys", []):
        if k.get("kty") == "RSA" and k.get("kid"):
            n = int.from_bytes(_b64(k["n"]), "big")
            e = int.from_bytes(_b64(k["e"]), "big")
            keys[k["kid"]] = rsa.RSAPublicNumbers(e, n).public_key()
    _keys_cache.update(at=time.time(), keys=keys)
    return keys


def _true(value) -> bool:
    return value in (True, "true")


def verify_identity_token(token: str, audiences: frozenset[str] | set[str] | tuple[str, ...],
                          now: float | None = None) -> AppleIdentity:
    invalid = AppleAuthError("Login da Apple inválido. Tente de novo.")
    try:
        head_b64, body_b64, sig_b64 = token.split(".")
        header = json.loads(_b64(head_b64))
        claims = json.loads(_b64(body_b64))
        signature = _b64(sig_b64)
    except (ValueError, TypeError) as exc:
        raise invalid from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise invalid
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise invalid
    key = _public_keys().get(header["kid"]) or _public_keys(force=True).get(header["kid"])
    if key is None:
        raise invalid
    try:
        key.verify(signature, f"{head_b64}.{body_b64}".encode(), padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise invalid from exc

    now = time.time() if now is None else now
    aud = claims.get("aud")
    if claims.get("iss") != ISSUER or not isinstance(aud, str) or aud not in audiences:
        raise invalid
    try:
        exp, iat = float(claims.get("exp", 0)), float(claims.get("iat", now))
    except (TypeError, ValueError) as exc:
        raise invalid from exc
    if exp < now - CLOCK_SKEW or iat > now + CLOCK_SKEW:
        raise AppleAuthError("O login da Apple expirou. Tente de novo.")
    if not claims.get("sub"):
        raise invalid
    email = str(claims.get("email") or "").strip().lower()
    if email and not _true(claims.get("email_verified")):
        raise AppleAuthError("Este e-mail da Apple ainda não foi verificado.")
    return AppleIdentity(sub=str(claims["sub"]), email=email, private_email=_true(claims.get("is_private_email")))
