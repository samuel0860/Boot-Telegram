"""Produtos diversos: o bot não publica itens iguais ou parecidos.

Duas ofertas são "parecidas" quando o nome tem quase as mesmas palavras (ignorando cor, tamanho, quantidade e
palavras de enfeite). Assim "Fone Bluetooth TWS Preto" e "Fone TWS Bluetooth Branco com Case" contam como o mesmo
tipo de produto, mesmo vindo de lojas ou vendedores diferentes.

A escolha de cada busca faz duas coisas:
  1. não leva dois parecidos na mesma busca, nem um parecido com o que saiu nas últimas horas;
  2. espalha: primeiro uma oferta de cada palavra-chave/categoria/loja, e só depois repete a origem.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Hashable, Iterable, Sequence
from typing import TypeVar

T = TypeVar("T")

# Parte das palavras em comum (união) a partir da qual dois nomes contam como parecidos.
SIMILARITY = 2 / 3

# Palavras que não dizem "que produto é": cor, tamanho, quantidade e enfeite de anúncio.
STOPWORDS = frozenset("""
de da do das dos para com e a o as os um uma em no na nos nas por ao aos pra
kit conjunto unidade unidades und un pcs pc peca pecas par pares
original novo nova oferta promocao frete gratis lancamento premium top super mega ultra
preto preta branco branca azul vermelho vermelha verde rosa cinza amarelo amarela roxo roxa laranja dourado dourada
prata marrom bege grafite vinho
pequeno pequena medio media grande
""".split())

_WORDS = re.compile(r"[a-z0-9]+")


def tokens(title: str) -> frozenset[str]:
    """Palavras que identificam o produto (sem acento, sem cor/tamanho, singular)."""
    text = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode().lower()
    out = set()
    for word in _WORDS.findall(text):
        if word in STOPWORDS or len(word) < 2:
            continue
        if word.isdigit() and len(word) < 3:      # "2", "10": quantidade, não modelo
            continue
        if len(word) > 4 and word.endswith("s"):  # fones -> fone
            word = word[:-1]
        out.add(word)
    return frozenset(out)


def similar(a: frozenset[str], b: frozenset[str]) -> bool:
    if not a or not b:
        return False
    return len(a & b) / len(a | b) >= SIMILARITY


def pick(candidates: Sequence[T], limit: int, *, title_of: Callable[[T], str], group_of: Callable[[T], Hashable],
         recent_titles: Iterable[str] = ()) -> tuple[list[T], int]:
    """Escolhe até `limit` ofertas (já em ordem de preferência) sem repetir nem parecer.

    Retorna (escolhidas na ordem original, quantas foram deixadas de fora por serem parecidas).
    """
    recent = [t for t in (tokens(x) for x in recent_titles) if t]
    info = [(c, tokens(title_of(c))) for c in candidates]
    chosen: dict[int, frozenset[str]] = {}        # posição -> palavras

    def fits(words: frozenset[str]) -> bool:
        return not any(similar(words, r) for r in recent) and not any(similar(words, w) for w in chosen.values())

    used_groups: set[Hashable] = set()
    for i, (c, words) in enumerate(info):          # 1ª passada: uma de cada origem
        if len(chosen) >= limit:
            break
        group = group_of(c)
        if group not in used_groups and fits(words):
            chosen[i] = words
            used_groups.add(group)
    for i, (_, words) in enumerate(info):          # 2ª passada: completa com as que sobraram
        if len(chosen) >= limit:
            break
        if i not in chosen and fits(words):
            chosen[i] = words

    leftovers = [words for i, (_, words) in enumerate(info) if i not in chosen]
    skipped = sum(1 for w in leftovers if any(similar(w, r) for r in recent) or any(similar(w, x) for x in chosen.values()))
    return [info[i][0] for i in sorted(chosen)], skipped
