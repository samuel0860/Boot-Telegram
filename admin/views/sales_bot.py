"""Bot de vendas do cliente: token do Telegram, Mercado Pago e contato de suporte (por conta)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from admin.auth import current_admin, require_superuser, verify_csrf
from admin.common import audit, current_account, current_plan, flash, redirect, render
from core import alert_service, settings_service, tenancy
from core.tenancy import ALL_ACCOUNTS
from database import get_db
from models import AdminUser, OfferBot
from offers import bots as offer_bots
from sales import account_config

router = APIRouter()
telegram_transport = None     # testes trocam pela resposta falsa do Telegram


def _allowed(db: Session) -> bool:
    acct = current_account(db)
    return bool(acct and (acct.is_platform or current_plan(db).sales_bot))


@router.get("/sales-bot", response_class=HTMLResponse)
def sales_bot_page(request: Request, admin: AdminUser = Depends(current_admin), db: Session = Depends(get_db)):
    values = settings_service.get_all(db)
    cfg = account_config.from_values(values, tenancy.account_or_primary())
    return render(request, "admin/sales_bot.html", admin, cfg=cfg, allowed=_allowed(db),
                  online=alert_service.bot_online(values),
                  support=values.get("sales_support_contact", ""),
                  from_env={"token": not values.get("sales_bot_token") and bool(cfg.bot_token),
                            "mp": not values.get("mp_access_token") and bool(cfg.mp_access_token)})


@router.post("/sales-bot/token")
def sales_bot_token(request: Request, token: str = Form(..., max_length=100), _csrf: None = Depends(verify_csrf),
                    admin: AdminUser = Depends(require_superuser), db: Session = Depends(get_db)):
    if not _allowed(db):
        return redirect("/admin/billing")
    token = token.strip()
    try:
        me = offer_bots.telegram_get_me(token, transport=telegram_transport)
    except offer_bots.BotError as exc:
        flash(request, str(exc), "error")
        return redirect("/admin/sales-bot")
    owner = account_config.owner_of_bot_id(db, me.id)
    in_offers = db.scalar(select(OfferBot.id).where(OfferBot.telegram_id == me.id),
                          execution_options={ALL_ACCOUNTS: True})
    if (owner and owner != tenancy.account_or_primary()) or in_offers:
        flash(request, "Esse bot do Telegram já está em uso (como bot de ofertas ou em outra conta). "
                       "Crie um bot novo no @BotFather só para vendas.", "error")
        return redirect("/admin/sales-bot")
    settings_service.set_values(db, {"sales_bot_token": token, "sales_bot_id": str(me.id),
                                     "sales_bot_username": me.username}, admin.id)
    audit(db, request, admin, "sales_bot_token_set", bot=me.username)
    db.commit()
    flash(request, f"Bot @{me.username} conectado. Ele entra no ar em até 1 minuto.")
    return redirect("/admin/sales-bot")


@router.post("/sales-bot/token/remove")
def sales_bot_token_remove(request: Request, _csrf: None = Depends(verify_csrf),
                           admin: AdminUser = Depends(require_superuser), db: Session = Depends(get_db)):
    settings_service.set_values(db, {"sales_bot_token": "", "sales_bot_id": "", "sales_bot_username": ""}, admin.id)
    audit(db, request, admin, "sales_bot_token_removed")
    db.commit()
    flash(request, "Token removido: o bot de vendas desliga em até 1 minuto.", "warn")
    return redirect("/admin/sales-bot")


@router.post("/sales-bot/payments")
def sales_bot_payments(request: Request, mp_access_token: str = Form("", max_length=200),
                       mp_webhook_secret: str = Form("", max_length=200), support: str = Form("", max_length=120),
                       _csrf: None = Depends(verify_csrf), admin: AdminUser = Depends(require_superuser),
                       db: Session = Depends(get_db)):
    if not _allowed(db):
        return redirect("/admin/billing")
    updates = {"sales_support_contact": support.strip()}
    token = mp_access_token.strip()
    if token:
        if not token.startswith(("APP_USR-", "TEST-")):
            flash(request, "O Access Token do Mercado Pago começa com APP_USR- (produção) ou TEST- (teste).", "error")
            return redirect("/admin/sales-bot")
        updates["mp_access_token"] = token
    if mp_webhook_secret.strip():
        updates["mp_webhook_secret"] = mp_webhook_secret.strip()
    settings_service.set_values(db, updates, admin.id)
    audit(db, request, admin, "sales_payments_saved", token=bool(token), secret=bool(mp_webhook_secret.strip()))
    db.commit()
    flash(request, "Dados de pagamento salvos.")
    return redirect("/admin/sales-bot")
