"""API do app: bot de vendas por PIX e catálogo (api/v1_sales.py) — mesmas regras do painel e isolamento entre contas."""
from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from admin.auth import hash_password
from core import tenancy
from core.tenancy import ALL_ACCOUNTS
from database import session_scope
from models import (
    AccessLog,
    AccessType,
    Account,
    AdminUser,
    Category,
    ContentType,
    Coupon,
    OfferBot,
    PaymentStatus,
    Plan,
    Product,
    User,
)
from sales import account_config, payment_service
from sales.user_service import register_telegram_user

PASSWORD = "SenhaForte123"
TOKEN = "987654321:AAH-clienteDeVendasToken_abcdefghijk"
API = "/api/v1"


def _tg(bot_id=987654321, username="LojaMariaVendasBot"):
    return httpx.MockTransport(lambda req: httpx.Response(
        200, json={"ok": True, "result": {"id": bot_id, "username": username, "first_name": "Loja"}}))


def _account(name: str, plan: str = "pro", username: str | None = None, superuser: bool = True) -> int:
    with session_scope() as s:
        acc = Account(name=name, plan=plan)
        s.add(acc)
        s.flush()
        s.add(AdminUser(account_id=acc.id, username=username or name.lower().replace(" ", "."),
                        password_hash=hash_password(PASSWORD), is_superuser=superuser))
        return acc.id


def _add_admin(account_id: int, username: str, superuser: bool) -> None:
    with session_scope() as s:
        s.add(AdminUser(account_id=account_id, username=username, password_hash=hash_password(PASSWORD),
                        is_superuser=superuser))


@pytest.fixture
def c():
    from app import app

    with TestClient(app) as client:
        yield client


def _h(c, username: str) -> dict:
    r = c.post(f"{API}/auth/login", json={"username": username, "password": PASSWORD, "device": "teste"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


@pytest.fixture
def maria():
    return _account("Loja da Maria", username="maria")


def _pay(fake_client, result) -> None:
    pid = next(p for p, d in fake_client.payments.items() if d["external_reference"] == result.order_public_id)
    fake_client.set_status(pid, PaymentStatus.APPROVED)
    payment_service.reconcile_order(result.order_public_id, fake_client)


def _seed_sales(account_id: int, fake_client, telegram_id: int = 555000111) -> dict:
    """Catálogo + cliente + um pedido pago (com cupom) e um pendente na conta informada."""
    code = "CASA10" if account_id == 1 else "PROMO10"
    with tenancy.use_account(account_id):
        with session_scope() as s:
            cat = Category(name="VIP", slug=f"vip-{account_id}")   # slugs únicos: a migração de volta exige
            prod = Product(name="Grupo", slug=f"grupo-{account_id}", category=cat,
                           content_type=ContentType.TELEGRAM_CHAT, content_value="-1001234567890")
            plan = Plan(name="Mensal", slug=f"mensal-{account_id}", price=Decimal("15.00"),
                        access_type=AccessType.SUBSCRIPTION, duration_days=30, products=[prod])
            s.add(plan)
            s.flush()
            coupon = Coupon(code=code, percent_off=10)
            s.add(coupon)
            s.flush()
            ids = {"plan": plan.id, "product": prod.id, "category": cat.id, "coupon": coupon.id}
        cust = register_telegram_user(telegram_id=telegram_id, username="cliente", first_name="Ana", last_name=None,
                                      language_code="pt-br", source="tiktok")
        paid = payment_service.create_pix_checkout(cust.telegram_id, ids["plan"], fake_client, code)
        _pay(fake_client, paid)
        other = register_telegram_user(telegram_id=telegram_id + 1, username="bia", first_name="Bia", last_name=None,
                                       language_code="pt-br", source=None)
        payment_service.create_pix_checkout(other.telegram_id, ids["plan"], fake_client)
        ids.update(customer=cust.id, other_customer=other.id, paid_order=paid.order_id)
    return ids


# --------------------------------------------------------------------------- #
# Bot de vendas
# --------------------------------------------------------------------------- #
def test_sales_bot_page_token_and_payments(c, maria):
    from api import v1_sales

    h = _h(c, "maria")
    page = c.get(f"{API}/sales-bot", headers=h).json()
    assert page["allowed"] is True and page["can_edit"] is True and page["bot"]["connected"] is False
    assert page["payments"]["webhook_url"] == f"https://exemplo.com.br/webhooks/mercadopago/{maria}"
    assert page["bot"]["status"] == "missing" and [t["key"] for t in page["tiles"]] == ["bot", "payments", "webhook"]

    v1_sales.telegram_transport = _tg()
    try:
        r = c.post(f"{API}/sales-bot/token", headers=h, json={"token": TOKEN})
        assert r.status_code == 200, r.text
        bot = r.json()["sales_bot"]["bot"]
        assert bot["username"] == "LojaMariaVendasBot" and bot["connected"] and bot["can_remove"]
        assert TOKEN not in r.text and bot["token_masked"] == "9876…hijk"
        bad = c.post(f"{API}/sales-bot/token", headers=h, json={"token": "abc"})
        assert bad.status_code == 422 and bad.json()["detail"]["code"] == "token_invalid"
        assert bad.json()["detail"]["errors"]
    finally:
        v1_sales.telegram_transport = None

    bad = c.put(f"{API}/sales-bot/payments", headers=h, json={"mp_access_token": "errado"})
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "payments_invalid"
    r = c.put(f"{API}/sales-bot/payments", headers=h,
              json={"mp_access_token": "APP_USR-1234567890", "mp_webhook_secret": "segredo-123", "support": "@maria"})
    pay = r.json()["sales_bot"]["payments"]
    assert pay["connected"] and pay["webhook_ready"] and pay["access_token_masked"] == "APP_USR-…7890"
    assert "APP_USR-1234567890" not in r.text and "segredo-123" not in r.text
    assert r.json()["sales_bot"]["support"] == "@maria"
    # vazio mantém o que já estava (como no site)
    c.put(f"{API}/sales-bot/payments", headers=h, json={"mp_access_token": ""})
    cfg = account_config.for_account(account_id=maria)
    assert cfg.mp_access_token == "APP_USR-1234567890" and cfg.bot_username == "LojaMariaVendasBot"
    assert c.get(f"{API}/sales-bot", headers=h).json()["support"] == "@maria"

    r = c.delete(f"{API}/sales-bot/token", headers=h)
    assert r.status_code == 200 and r.json()["sales_bot"]["bot"]["connected"] is False
    with session_scope() as s:
        actions = s.scalars(select(AccessLog).where(AccessLog.action.like("sales_%")),
                            execution_options={ALL_ACCOUNTS: True}).all()
        assert {a.action for a in actions} >= {"sales_bot_token_set", "sales_payments_saved", "sales_bot_token_removed"}
        assert all(a.details.get("via") == "app" and a.account_id == maria for a in actions)


def test_sales_bot_token_in_use(c, maria):
    from api import v1_sales

    with tenancy.use_account(1), session_scope() as s:
        s.add(OfferBot(name="Ofertas", telegram_id=987654321))
    v1_sales.telegram_transport = _tg()
    try:
        r = c.post(f"{API}/sales-bot/token", headers=_h(c, "maria"), json={"token": TOKEN})
        assert r.status_code == 409 and r.json()["detail"]["code"] == "token_in_use"
    finally:
        v1_sales.telegram_transport = None


def test_plan_without_sales_bot(c):
    _account("Loja Gratis", plan="gratis", username="gratis")
    h = _h(c, "gratis")
    page = c.get(f"{API}/sales-bot", headers=h).json()
    assert page["allowed"] is False and page["upgrade"]["title"] == "Disponível no plano Pro"
    for path in ("/products", "/sales-plans", "/categories", "/coupons", "/orders", "/payments", "/customers",
                 "/subscriptions", "/sales-funnel"):
        r = c.get(API + path, headers=h)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "plan_required", path
    r = c.post(f"{API}/categories", headers=h, json={"name": "X"})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "plan_required"


def test_only_main_admin_edits(c, maria):
    _add_admin(maria, "ajudante", superuser=False)
    h = _h(c, "ajudante")
    assert c.get(f"{API}/sales-bot", headers=h).json()["can_edit"] is False
    for method, path, body in (("post", "/sales-bot/token", {"token": TOKEN}),
                               ("put", "/sales-bot/payments", {"support": "x"}),
                               ("delete", "/sales-bot/token", None),
                               ("post", "/products", {"name": "X", "content_type": "text", "content_value": "y"}),
                               ("post", "/sales-plans", {"name": "X", "price": "1.00"}),
                               ("post", "/categories", {"name": "X"}),
                               ("post", "/coupons", {"code": "ABC", "percent_off": 10})):
        r = getattr(c, method)(API + path, headers=h, **({"json": body} if body else {}))
        assert r.status_code == 403 and r.json()["detail"]["code"] == "forbidden", path
    assert c.get(f"{API}/products", headers=h).status_code == 200


# --------------------------------------------------------------------------- #
# Catálogo
# --------------------------------------------------------------------------- #
def test_catalog_crud_and_validations(c, maria):
    h = _h(c, "maria")
    cat = c.post(f"{API}/categories", headers=h, json={"name": "Área VIP", "description": "Top"})
    assert cat.status_code == 201, cat.text
    cat = cat.json()["category"]
    assert cat["slug"] == "area-vip" and cat["products_count"] == 0
    dup = c.post(f"{API}/categories", headers=h, json={"name": "Área VIP"})
    assert dup.status_code == 422 and dup.json()["detail"]["code"] == "category_invalid"
    assert c.put(f"{API}/categories/{cat['id']}", headers=h, json={"sort_order": 3}).json()["category"]["sort_order"] == 3
    assert c.post(f"{API}/categories/{cat['id']}/toggle", headers=h).json()["is_active"] is False

    form = c.get(f"{API}/products/form", headers=h).json()
    assert [t["value"] for t in form["content_types"]][:2] == ["telegram_chat", "link"]
    assert form["categories"][0]["id"] == cat["id"]
    bad = c.post(f"{API}/products", headers=h, json={"name": "Grupo", "content_type": "telegram_chat",
                                                     "content_value": "123"})
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "product_invalid"
    assert "ID numérico" in bad.json()["detail"]["message"]
    bad = c.post(f"{API}/products", headers=h, json={"name": "L", "content_type": "link", "content_value": "http://x"})
    assert "https://" in bad.json()["detail"]["message"]
    p = c.post(f"{API}/products", headers=h, json={"name": "Grupo VIP", "content_type": "telegram_chat",
                                                   "content_value": "-1001234567890", "category_id": cat["id"]})
    assert p.status_code == 201, p.text
    prod = p.json()["product"]
    assert prod["slug"] == "grupo-vip" and prod["content_value"] == "-1001234567890"
    assert prod["category"]["name"] == "Área VIP" and prod["plans"] == []
    upd = c.put(f"{API}/products/{prod['id']}", headers=h, json={"description": "Novidades"}).json()["product"]
    assert upd["description"] == "Novidades" and upd["content_value"] == "-1001234567890"
    assert c.post(f"{API}/products/{prod['id']}/toggle", headers=h).json()["is_active"] is False

    plan_form = c.get(f"{API}/sales-plans/form", headers=h).json()
    assert {a["value"] for a in plan_form["access_types"]} == {"one_time", "subscription"}
    bad = c.post(f"{API}/sales-plans", headers=h, json={"name": "Mensal", "price": "9,90",
                                                        "access_type": "subscription"})
    assert bad.status_code == 422 and "duração" in bad.json()["detail"]["message"]
    bad = c.post(f"{API}/sales-plans", headers=h, json={"name": "Mensal", "price": "0", "access_type": "one_time"})
    assert bad.json()["detail"]["code"] == "plan_invalid"
    r = c.post(f"{API}/sales-plans", headers=h, json={"name": "Mensal", "price": "14.30", "access_type": "subscription",
                                                     "duration_days": 30, "product_ids": [prod["id"]]})
    assert r.status_code == 201, r.text
    plan = r.json()["plan"]
    assert plan["price"] == "14.30" and plan["duration_label"] == "1 mês" and plan["products"][0]["id"] == prod["id"]
    assert plan["sold"] == 0 and plan["slug"] == "mensal"
    dup = c.post(f"{API}/sales-plans", headers=h, json={"name": "Mensal", "price": "1", "access_type": "one_time"})
    assert dup.status_code == 422 and "slug" in dup.json()["detail"]["message"]
    upd = c.put(f"{API}/sales-plans/{plan['id']}", headers=h, json={"price": 19.9}).json()["plan"]
    assert upd["price"] == "19.90" and upd["products"][0]["id"] == prod["id"]
    assert c.post(f"{API}/sales-plans/{plan['id']}/toggle", headers=h).json()["is_active"] is False
    assert c.get(f"{API}/sales-plans/{plan['id']}", headers=h).json()["plan"]["is_active"] is False
    assert c.get(f"{API}/products/{prod['id']}", headers=h).json()["product"]["plans"][0]["name"] == "Mensal"

    # validação do corpo no formato do app
    bad = c.post(f"{API}/sales-plans", headers=h, json={"name": "X", "product_ids": "abc"})
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "invalid_request"
    assert bad.json()["detail"]["errors"]

    # cupons
    assert c.get(f"{API}/coupons/form", headers=h).json()["plans"][0]["id"] == plan["id"]
    bad = c.post(f"{API}/coupons", headers=h, json={"code": "a b", "percent_off": 95, "valid_until": "31/12/2026"})
    assert bad.status_code == 422 and len(bad.json()["detail"]["errors"]) == 3
    r = c.post(f"{API}/coupons", headers=h, json={"code": "promo10", "percent_off": "10", "plan_id": plan["id"],
                                                  "max_uses": 5, "valid_until": "2026-12-31"})
    assert r.status_code == 201, r.text
    cp = r.json()["coupon"]
    assert cp["code"] == "PROMO10" and cp["valid_until_day"] == "2026-12-31" and cp["plan"]["name"] == "Mensal"
    assert cp["uses"] == 0 and cp["revenue"] == "0.00"
    dup = c.post(f"{API}/coupons", headers=h, json={"code": "PROMO10", "percent_off": 5})
    assert "Já existe um cupom PROMO10." in dup.json()["detail"]["errors"]
    assert c.post(f"{API}/coupons/{cp['id']}/toggle", headers=h).json()["is_active"] is False
    lst = c.get(f"{API}/coupons", headers=h).json()
    assert lst["items"][0]["code"] == "PROMO10" and lst["link_template"].endswith("?start=tiktok__CODIGO")

    with session_scope() as s:
        acts = s.scalars(select(AccessLog).where(AccessLog.admin_user_id.is_not(None)),
                         execution_options={ALL_ACCOUNTS: True}).all()
        mine = {"category_saved", "category_toggled", "product_saved", "product_toggled", "plan_created",
                "plan_updated", "plan_toggled", "coupon_created", "coupon_toggled"}
        assert mine <= {a.action for a in acts}
        assert all(a.details["via"] == "app" and a.account_id == maria for a in acts if a.action in mine)


def test_content_value_hidden_for_helpers(c, maria, fake_client):
    ids = _seed_sales(maria, fake_client)
    _add_admin(maria, "ajudante", superuser=False)
    h = _h(c, "ajudante")
    prod = c.get(f"{API}/products/{ids['product']}", headers=h).json()
    assert "content_value" not in prod["product"] and prod["can_edit"] is False
    assert "content_value" not in c.get(f"{API}/products", headers=h).json()["items"][0]


# --------------------------------------------------------------------------- #
# Pedidos, pagamentos, assinaturas, clientes, funil
# --------------------------------------------------------------------------- #
def test_orders_payments_customers(c, maria, fake_client):
    ids = _seed_sales(maria, fake_client)
    h = _h(c, "maria")

    orders = c.get(f"{API}/orders", headers=h).json()
    assert orders["total"] == 2 and orders["page"] == 1 and orders["per_page"] == 50
    assert {s["value"] for s in orders["statuses"]} >= {"pending", "paid", "refunded"}
    paid = c.get(f"{API}/orders?status=paid", headers=h).json()
    assert paid["total"] == 1
    item = paid["items"][0]
    assert item["amount"] == "13.50" and item["coupon"]["code"] == "PROMO10" and item["status_label"] == "Pago"
    assert item["user"]["display_name"] == "Ana (@cliente)" and item["plan"]["name"] == "Mensal"
    detail = c.get(f"{API}/orders/{item['id']}", headers=h).json()["order"]
    assert detail["payments"][0]["status"] == "approved" and detail["subscription"]["status"] == "active"

    pays = c.get(f"{API}/payments?status=approved", headers=h).json()
    assert pays["total"] == 1 and pays["items"][0]["order_id"] == item["id"]
    pay = c.get(f"{API}/payments/{pays['items'][0]['id']}", headers=h).json()["payment"]
    assert pay["amount"] == "13.50" and pay["pix_qr_code"].startswith("00020126")
    assert c.get(f"{API}/payments?status=xyz", headers=h).json()["status"] == ""

    cust = c.get(f"{API}/customers?q=ana", headers=h).json()
    assert cust["total"] == 1 and cust["items"][0]["id"] == ids["customer"]
    assert c.get(f"{API}/customers?q=555000112", headers=h).json()["items"][0]["first_name"] == "Bia"
    full = c.get(f"{API}/customers/{ids['customer']}", headers=h).json()
    assert full["orders"][0]["payments"] and full["subscriptions"][0]["can_revoke"] is True
    assert c.post(f"{API}/customers/{ids['customer']}/block", headers=h,
                  json={"blocked": True}).json()["customer"]["is_blocked"] is True
    assert c.get(f"{API}/customers/{ids['customer']}", headers=h).json()["history"][0]["details"]["via"] == "app"

    subs = c.get(f"{API}/subscriptions", headers=h).json()
    assert subs["total"] == 1 and subs["status"] == "active"
    sub_id = subs["items"][0]["id"]
    r = c.post(f"{API}/subscriptions/{sub_id}/revoke", headers=h, json={"reason": "pedido do cliente"})
    assert r.status_code == 200 and r.json()["subscription"]["status"] == "revoked"
    again = c.post(f"{API}/subscriptions/{sub_id}/revoke", headers=h)
    assert again.status_code == 409 and again.json()["detail"]["code"] == "already_revoked"
    assert c.get(f"{API}/subscriptions?status=revoked", headers=h).json()["total"] == 1

    funnel = c.get(f"{API}/sales-funnel?period=all", headers=h).json()
    assert funnel["total"]["users"] == 2 and funnel["total"]["revenue"] == "13.50"
    assert {r["source"] for r in funnel["rows"]} == {"tiktok", "(direto)"}

    r = c.post(f"{API}/customers/{ids['customer']}/anonymize", headers=h)
    assert r.status_code == 200 and r.json()["customer"]["username"] is None
    assert c.get(f"{API}/orders?status=paid", headers=h).json()["total"] == 1     # pedidos ficam
    with session_scope() as s:
        logs = {a.action: a.details for a in s.scalars(select(AccessLog), execution_options={ALL_ACCOUNTS: True})}
        assert logs["user_anonymized"]["via"] == "app" and "user_blocked" not in logs    # histórico apagado (LGPD)


def test_accounts_are_isolated(c, maria, fake_client):
    """A Maria não vê nem altera produtos, pedidos, cupons ou clientes da conta principal (e vice-versa)."""
    mine = _seed_sales(maria, fake_client, telegram_id=700)
    theirs = _seed_sales(1, fake_client, telegram_id=900)
    with session_scope() as s:
        s.add(AdminUser(account_id=1, username="dono", password_hash=hash_password(PASSWORD), is_superuser=True))
    h = _h(c, "maria")

    assert [p["id"] for p in c.get(f"{API}/products", headers=h).json()["items"]] == [mine["product"]]
    assert [p["id"] for p in c.get(f"{API}/sales-plans", headers=h).json()["items"]] == [mine["plan"]]
    assert [p["id"] for p in c.get(f"{API}/categories", headers=h).json()["items"]] == [mine["category"]]
    assert [p["id"] for p in c.get(f"{API}/coupons", headers=h).json()["items"]] == [mine["coupon"]]
    assert {o["user"]["telegram_id"] for o in c.get(f"{API}/orders", headers=h).json()["items"]} == {700, 701}
    assert c.get(f"{API}/payments", headers=h).json()["total"] == 2
    assert {u["id"] for u in c.get(f"{API}/customers", headers=h).json()["items"]} == \
        {mine["customer"], mine["other_customer"]}
    assert c.get(f"{API}/subscriptions?status=all", headers=h).json()["total"] == 1

    for path in (f"/products/{theirs['product']}", f"/sales-plans/{theirs['plan']}",
                 f"/categories/{theirs['category']}", f"/coupons/{theirs['coupon']}",
                 f"/orders/{theirs['paid_order']}", f"/customers/{theirs['customer']}"):
        r = c.get(API + path, headers=h)
        assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found", path
    for method, path, body in (("put", f"/products/{theirs['product']}", {"name": "hack"}),
                               ("post", f"/products/{theirs['product']}/toggle", None),
                               ("put", f"/sales-plans/{theirs['plan']}", {"price": "1.00"}),
                               ("post", f"/sales-plans/{theirs['plan']}/toggle", None),
                               ("put", f"/categories/{theirs['category']}", {"name": "hack"}),
                               ("post", f"/coupons/{theirs['coupon']}/toggle", None),
                               ("post", f"/customers/{theirs['customer']}/block", {"blocked": True}),
                               ("post", f"/customers/{theirs['customer']}/anonymize", None)):
        r = getattr(c, method)(API + path, headers=h, **({"json": body} if body else {}))
        assert r.status_code == 404, (path, r.text)
    # ids de outra conta em formulários não passam
    r = c.post(f"{API}/products", headers=h, json={"name": "X", "content_type": "text", "content_value": "y",
                                                   "category_id": theirs["category"]})
    assert r.status_code == 422 and r.json()["detail"]["message"] == "Categoria inválida."
    r = c.post(f"{API}/coupons", headers=h, json={"code": "NOVO", "percent_off": 5, "plan_id": theirs["plan"]})
    assert "Plano inválido." in r.json()["detail"]["errors"]
    r = c.post(f"{API}/sales-plans", headers=h, json={"name": "Pack", "price": "5", "access_type": "one_time",
                                                     "product_ids": [theirs["product"]]})
    assert r.status_code == 201 and r.json()["plan"]["products"] == []
    # mesmo código de cupom pode existir em contas diferentes
    assert c.post(f"{API}/coupons", headers=h, json={"code": "OUTRO", "percent_off": 5}).status_code == 201

    with tenancy.use_account(1), session_scope() as s:
        p = s.get(Product, theirs["product"])
        assert p.name == "Grupo" and p.is_active
        assert s.get(User, theirs["customer"]).is_blocked is False
        assert s.get(User, theirs["customer"]).username == "cliente"
        assert s.get(Coupon, theirs["coupon"]).is_active

    hd = _h(c, "dono")
    assert [p["id"] for p in c.get(f"{API}/products", headers=hd).json()["items"]] == [theirs["product"]]
    assert c.get(f"{API}/customers/{mine['customer']}", headers=hd).status_code == 404
