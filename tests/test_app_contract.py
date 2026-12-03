"""Contrato com o APP: a API não pode perder endpoint nem campo que o aplicativo já publicado usa.

- tests/contract/endpoints.json: chamadas que o app faz ("METODO /caminho/{}").
- tests/contract/<nome>.json: formato (chaves e tipos) das respostas que o app lê.
Os dois arquivos são gerados por `scripts/contract_snapshot.py` a partir do código e dos testes do app.
Campo NOVO na API pode (o app ignora). Campo que SOME ou muda de tipo quebra o app antigo e falha aqui.
Para mudar de verdade: publique o app novo e só depois suba `min_version` em /admin/platform.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from admin.auth import hash_password
from database import session_scope
from models import AdminUser
from tests.fakes import G1, FakeEvolution, make_bot, make_post
from tests.test_offers import _getme

CONTRACT = Path(__file__).parent / "contract"
PASSWORD = "SenhaForte123"


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #
def _norm(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path)


def test_every_endpoint_the_app_calls_exists_with_the_same_method():
    from app import app

    served = set()
    for route in app.routes:
        path = getattr(route, "path", "")
        if path.startswith("/api/v1"):
            for method in getattr(route, "methods", None) or ():
                served.add(f"{method} {_norm(path[len('/api/v1'):])}")
    wanted = json.loads((CONTRACT / "endpoints.json").read_text())

    def served_by_family(endpoint: str) -> bool:
        # o app usa /stores/$chave/connect para a chave "tiktok"; no servidor a rota é /stores/tiktok/connect
        method, path = endpoint.split(" ", 1)
        if not path.startswith("/stores/{}/"):
            return False
        return any(e.startswith(f"{method} /stores/") and e.endswith(path[len("/stores/{}"):]) for e in served)

    missing = [e for e in wanted if e not in served and not served_by_family(e)]
    assert not missing, ("O app chama endpoint que não existe mais (ou mudou de método): " + ", ".join(missing)
                         + ". Publique o app novo antes de remover/renomear.")


def test_app_endpoint_list_is_documented():
    docs = (Path(__file__).parents[1] / "docs" / "API.md").read_text()
    wanted = json.loads((CONTRACT / "endpoints.json").read_text())
    undocumented = [e for e in wanted
                    if not any(part in docs for part in (e.split(" ", 1)[1].split("{}")[0].rstrip("/"),))]
    assert not undocumented, "Endpoints usados pelo app e ausentes da docs/API.md: " + ", ".join(undocumented)


# --------------------------------------------------------------------------- #
# Formato das respostas
# --------------------------------------------------------------------------- #
def _kind(v) -> str:
    if v is None:
        return "any"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int | float):
        return "number"
    if isinstance(v, str):
        return "string"
    return "list" if isinstance(v, list) else "object"


def violations(actual, shape, path: str = "$") -> list[str]:
    """Campo que sumiu ou mudou de tipo. `null` na resposta é aceito (o app trata como ausente)."""
    if actual is None or shape["$"] == "any":
        return []
    want = shape["$"]
    if _kind(actual) != want:
        return [f"{path}: o app espera {want}, a API devolveu {_kind(actual)}"]
    out: list[str] = []
    if want == "object":
        for key, sub in shape["keys"].items():
            if key not in actual:
                out.append(f"{path}.{key}: campo que o app lê sumiu da resposta")
            else:
                out += violations(actual[key], sub, f"{path}.{key}")
    elif want == "list" and shape["items"]:
        for item in actual:
            out += violations(item, shape["items"], f"{path}[]")
    return sorted(set(out))


def shape_of(name: str) -> dict:
    return json.loads((CONTRACT / f"{name}.json").read_text())


@pytest.fixture
def api():
    from admin.views import offers as views
    from app import app
    from offers import bots as bot_service

    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="dono", email="dono@loja.com", password_hash=hash_password(PASSWORD),
                        is_superuser=True))
    fake = FakeEvolution(state="missing")
    old = views.wa_client_factory, views.telegram_get_me
    views.wa_client_factory = fake.client
    views.telegram_get_me = lambda token: bot_service.telegram_get_me(token, transport=_getme())
    with TestClient(app) as c:
        r = c.post("/api/v1/auth/login", json={"username": "dono", "password": PASSWORD, "device": "teste"})
        assert r.status_code == 200, r.text
        c.login_body = r.json()
        c.headers["Authorization"] = "Bearer " + r.json()["token"]
        yield c
    views.wa_client_factory, views.telegram_get_me = old


def _assert_contract(name: str, body) -> None:
    problems = violations(body, shape_of(name))
    assert not problems, f"Contrato com o app quebrado em '{name}':\n" + "\n".join(problems)


def test_login_response_keeps_the_shape_the_app_reads(api):
    _assert_contract("login", api.login_body)


@pytest.mark.parametrize("path,name", [
    ("/api/v1/app/config", "app_config"),
    ("/api/v1/dashboard", "dashboard"),
    ("/api/v1/bots", "bots"),
    ("/api/v1/bots/options", "bot_options"),
    ("/api/v1/offers", "offers"),
    ("/api/v1/plans", "plans"),
    ("/api/v1/finance?period=30", "finance"),
    ("/api/v1/devices", "devices"),
])
def test_responses_keep_the_shape_the_app_reads(api, path, name):
    bot = make_bot("Ofertas", telegram=("@canal1",), whatsapp=(G1,))
    make_post(bot, "MLB1")
    r = api.get(path)
    assert r.status_code == 200, r.text
    _assert_contract(name, r.json())


def test_bot_detail_and_whatsapp_connect_keep_their_shape(api):
    bot = make_bot("Ofertas", telegram=("@canal1",), whatsapp=(G1,))
    make_post(bot, "MLB1")
    r = api.get(f"/api/v1/bots/{bot}")
    assert r.status_code == 200
    _assert_contract("bot_detail", r.json())
    r = api.post(f"/api/v1/bots/{bot}/whatsapp/connect")
    assert r.status_code == 200, r.text
    _assert_contract("whatsapp_connect", r.json())


# --------------------------------------------------------------------------- #
# O próprio teste: pega mesmo a quebra?
# --------------------------------------------------------------------------- #
def test_checker_detects_missing_fields_and_type_changes():
    shape = {"$": "object", "keys": {"id": {"$": "number"}, "name": {"$": "string"},
                                     "items": {"$": "list", "items": {"$": "object", "keys": {"x": {"$": "bool"}}}}}}
    assert violations({"id": 1, "name": "a", "items": [{"x": True}], "novo": 1}, shape) == []   # campo novo pode
    assert violations({"id": 1, "items": []}, shape) == ["$.name: campo que o app lê sumiu da resposta"]
    assert violations({"id": "1", "name": "a", "items": []}, shape) == ["$.id: o app espera number, a API devolveu string"]
    assert violations({"id": 1, "name": "a", "items": [{}]}, shape) == ["$.items[].x: campo que o app lê sumiu da resposta"]
    assert violations({"id": 1, "name": None, "items": []}, shape) == []                        # null aceito
