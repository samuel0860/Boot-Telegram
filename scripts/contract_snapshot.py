#!/usr/bin/env python3
"""Gera tests/contract/*.json a partir das respostas reais que o APP usa nos testes dele (test/fixtures do app).

Cada arquivo guarda só o FORMATO (chaves e tipos), nunca os valores. O teste tests/test_app_contract.py confere
que a API de verdade ainda devolve esse formato. Rode de novo quando o app passar a usar um campo novo:

    python3 scripts/contract_snapshot.py /caminho/do/app/test/fixtures
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

NAMES = ["login", "app_config", "dashboard", "bots", "bot_detail", "bot_options", "offers", "plans", "finance",
         "devices", "whatsapp_connect"]


def kind(v):
    if v is None:
        return "any"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int | float):
        return "number"
    if isinstance(v, str):
        return "string"
    return "list" if isinstance(v, list) else "object"


def shape(v):
    if isinstance(v, dict):
        return {"$": "object", "keys": {k: shape(x) for k, x in v.items()}}
    if isinstance(v, list):
        merged: dict = {}
        for item in v:
            s = shape(item)
            merged = s if not merged else merge(merged, s)
        return {"$": "list", "items": merged or None}
    return {"$": kind(v)}


def merge(a, b):
    if a["$"] == "any":
        return b
    if a["$"] != b["$"] or a["$"] not in ("object", "list"):
        return a
    if a["$"] == "list":
        ia, ib = a["items"], b["items"]
        return {"$": "list", "items": ia if ib is None else ib if ia is None else merge(ia, ib)}
    keys = dict(a["keys"])
    for k, s in b["keys"].items():
        keys[k] = merge(keys[k], s) if k in keys else s
    return {"$": "object", "keys": keys}


CALL = re.compile(r"\b(get|post|put|patch|delete|deleteWith)(?:<[^>]*>)?\(\s*'([^']+)'")


def endpoints(app_root: Path) -> list[str]:
    """Chamadas à API que o app faz (lib/data e lib/features): "METODO /caminho/{}" (parâmetros viram {})."""
    found = set()
    for path in list((app_root / "lib" / "data").rglob("*.dart")) + list((app_root / "lib" / "features").rglob("*.dart")):
        if path.name.endswith((".g.dart", ".freezed.dart")):
            continue
        for method, url in CALL.findall(path.read_text()):
            if not url.startswith("/"):
                continue
            url = re.sub(r"\$\{[^}]*\}|\$\w+", "{}", url.split("?")[0])
            found.add(f"{'DELETE' if method == 'deleteWith' else method.upper()} {url}")
    return sorted(found)


def main(src: str) -> None:
    out = Path(__file__).resolve().parents[1] / "tests" / "contract"
    out.mkdir(parents=True, exist_ok=True)
    (out / "endpoints.json").write_text(json.dumps(endpoints(Path(src).resolve().parents[1]), indent=1) + "\n")
    for name in NAMES:
        data = json.loads((Path(src) / f"{name}.json").read_text())
        (out / f"{name}.json").write_text(json.dumps(shape(data), indent=1, ensure_ascii=False, sort_keys=True) + "\n")
        print("ok", name)


if __name__ == "__main__":
    main(sys.argv[1])
