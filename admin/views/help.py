"""Guia rápido: o caminho até o primeiro post (com o progresso real da conta) e o passo a passo
de cada configuração (BotFather, canal, Shopee, Mercado Livre, Amazon, WhatsApp, bot de vendas)."""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from admin.auth import current_admin
from admin.common import current_account, current_plan, render
from config import settings
from core import settings_service
from database import get_db
from models import AdminUser, OfferBot, OfferPost, OfferTarget

router = APIRouter()


@dataclass
class Step:
    title: str
    desc: str
    done: bool
    href: str
    action: str
    guide: str = ""          # âncora do passo a passo nesta página
    current: bool = False


def journey(db: Session) -> list[Step]:
    """Os 6 passos até o primeiro post, marcados com o que a conta já fez."""
    values = settings_service.get_all(db)
    stores = bool((values.get("shopee_app_id") and values.get("shopee_secret"))
                  or (values.get("ml_app_id") and values.get("ml_secret_key"))
                  or (values.get("amazon_credential_id") and values.get("amazon_secret"))
                  or (values.get("aliexpress_app_key") and values.get("aliexpress_app_secret")))
    bots = db.scalars(select(OfferBot).order_by(OfferBot.id)).all()
    first = bots[0] if bots else None
    bot_url = f"/admin/offers/bots/{first.id}" if first else "/admin/offers/bots#novo"
    connected = any(b.telegram_username or b.wa_instance for b in bots)
    has_target = db.scalar(select(OfferTarget.id).where(OfferTarget.is_active.is_(True)).limit(1)) is not None
    posted = db.scalar(select(OfferPost.id).where(or_(OfferPost.posted_at.is_not(None),
                                                      OfferPost.wa_sent_at.is_not(None))).limit(1)) is not None
    steps = [
        Step("Conectar uma loja", "Shopee, Mercado Livre ou Amazon: é de lá que o bot tira as ofertas, já com o seu "
             "link de afiliado.", stores, "/admin/offers/settings", "Conectar loja", "shopee"),
        Step("Criar o bot de ofertas", "Dê um nome (ex.: Achadinhos da Ana). Você pode ter mais de um bot.",
             bool(bots), "/admin/offers/bots#novo", "Criar bot"),
        Step("Ligar o bot ao Telegram", "Crie um bot no @BotFather e cole o token (ou conecte um WhatsApp).",
             connected, f"{bot_url}?tab=telegram" if first else bot_url, "Colar token", "botfather"),
        Step("Escolher onde postar", "Coloque o bot como administrador do seu canal ou grupo e adicione-o como "
             "destino.", has_target, f"{bot_url}?tab=telegram" if first else bot_url, "Adicionar canal", "canal"),
        Step("Ligar o bot", "Confira lojas, filtros, horário e modelo do post no fluxo e clique em Ligar.",
             any(b.is_active for b in bots), f"{bot_url}?tab=fluxo" if first else bot_url, "Abrir fluxo", "fluxo"),
        Step("Primeiro post no ar", "O bot busca ofertas sozinho. Quer testar agora? Cole um link de produto em "
             "Postar pelo link.", posted, "/admin/offers", "Postar pelo link", "primeiro-post"),
    ]
    for step in steps:
        if not step.done:
            step.current = True
            break
    return steps


@router.get("/ajuda", response_class=HTMLResponse)
def help_page(request: Request, admin: AdminUser = Depends(current_admin), db: Session = Depends(get_db)):
    steps = journey(db)
    account = current_account(db)
    plan = current_plan(db)
    sales_allowed = bool(account and (account.is_platform or plan.sales_bot))
    return render(request, "admin/help.html", admin, steps=steps, done=sum(1 for s in steps if s.done),
                  plan=plan, sales_allowed=sales_allowed, whatsapp_allowed=bool(plan.whatsapp or
                                                                               (account and account.is_platform)),
                  support=settings.support_contact)
