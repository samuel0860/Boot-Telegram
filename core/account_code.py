"""Código do cliente na URL do painel: /admin/<código>/... (Sqids).

Isto é só DISCRIÇÃO: esconde o número da conta e dá a cada cliente um endereço próprio. Não é segurança:
quem protege os dados é o login e o isolamento por conta (um código de outra conta dá 404, e a sessão manda).
O alfabeto é embaralhado a partir da SECRET_KEY, então os códigos são só nossos e não dá para trocar um número
por outro por tentativa.
"""
from __future__ import annotations

import hashlib
import random
from functools import lru_cache

from sqids import Sqids

from config import settings

ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
MIN_LENGTH = 10


@lru_cache(maxsize=1)
def _sqids() -> Sqids:
    letters = list(ALPHABET)
    random.Random(int.from_bytes(hashlib.sha256(("sqids:" + settings.secret_key).encode()).digest(), "big")).shuffle(letters)
    return Sqids(alphabet="".join(letters), min_length=MIN_LENGTH)


def encode(account_id: int) -> str:
    return _sqids().encode([account_id])


def decode(code: str) -> int | None:
    """Número da conta, ou None se não for um código nosso (confere que o código é o canônico)."""
    if len(code) < MIN_LENGTH or not code.isalnum():
        return None
    ids = _sqids().decode(code)
    if len(ids) != 1 or ids[0] <= 0 or _sqids().encode(ids) != code:
        return None
    return ids[0]
