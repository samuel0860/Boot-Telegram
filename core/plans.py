"""Planos da assinatura e os limites de cada um.

O plano é da CONTA: o que o cliente assina vale no site, no app e nos bots (é tudo a mesma conta).
Preços provisórios (fictícios) até a definição final; o link de pagamento de cada plano vem do .env
(PLAN_CHECKOUT_PRO, PLAN_CHECKOUT_AGENCIA).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class PlanSpec:
    key: str
    name: str
    price: int                       # R$/mês (0 = grátis)
    max_offer_bots: int
    whatsapp: bool
    sales_bot: bool
    tagline: str
    daily_posts: int | None = None   # posts por dia somando todos os bots (None = sem limite)
    features: tuple[str, ...] = ()

    @property
    def is_free(self) -> bool:
        return self.price == 0

    @property
    def checkout_url(self) -> str:
        return os.getenv(f"PLAN_CHECKOUT_{self.key.upper()}", "").strip()


PLANS: dict[str, PlanSpec] = {
    "gratis": PlanSpec(
        "gratis", "Grátis", 0, 1, False, False, "Para conhecer: 1 bot no Telegram, 3 posts por dia",
        daily_posts=3,
        features=("1 bot de ofertas no Telegram", "3 posts por dia", "Shopee, Mercado Livre, Amazon, TikTok Shop e AliExpress",
                  "Postar pelo link", "Painel no site e no app")),
    "pro": PlanSpec(
        "pro", "Pro", 49, 3, True, True, "Posts sem limite, WhatsApp e 3 bots",
        features=("3 bots de ofertas", "Posts sem limite", "Grupos do WhatsApp", "Financeiro com comissões",
                  "Bot de vendas com PIX", "Tudo do plano Grátis")),
    "agencia": PlanSpec(
        "agencia", "Agência", 129, 10, True, True, "Para quem cuida de vários grupos e clientes",
        features=("10 bots de ofertas", "Posts sem limite", "Vários números de WhatsApp", "Suporte prioritário",
                  "Tudo do plano Pro")),
}
DEFAULT_PLAN = "gratis"
LEGACY = {"start": "gratis"}


def spec(plan_key: str | None) -> PlanSpec:
    key = LEGACY.get(plan_key or "", plan_key or "")
    return PLANS.get(key, PLANS[DEFAULT_PLAN])


GRACE_DAYS = 0   # o pagamento é avulso (InfinitePay): passou do prazo, volta ao Grátis na hora


def for_account(account) -> PlanSpec:
    """Plano EM VIGOR da conta: um plano pago vencido (paid_until + carência) volta a valer como Grátis."""
    if account is None:
        return PLANS[DEFAULT_PLAN]
    plan = spec(account.plan)
    if plan.is_free or account.is_platform or account.paid_until is None:
        return plan
    from datetime import timedelta

    from core.audit import utcnow

    if account.paid_until + timedelta(days=GRACE_DAYS) < utcnow():
        return PLANS[DEFAULT_PLAN]
    return plan


def expire_if_overdue(account) -> bool:
    """Plano pago vencido: a conta passa a ser Grátis de verdade (e guarda qual plano acabou, para avisar).
    Quem chama confirma a transação. Devolve True se mudou."""
    if account is None or account.is_platform or account.paid_until is None or spec(account.plan).is_free:
        return False
    from datetime import timedelta

    from core.audit import utcnow

    if account.paid_until + timedelta(days=GRACE_DAYS) >= utcnow():
        return False
    account.plan_expired_from, account.plan_expired_at = account.plan, account.paid_until
    account.plan, account.paid_until = DEFAULT_PLAN, None
    return True


def expiry_notice(account) -> dict | None:
    """Aviso para mostrar no painel: plano que acabou ou que está para vencer (até 5 dias)."""
    if account is None or account.is_platform:
        return None
    if account.plan_expired_from:
        old = spec(account.plan_expired_from)
        return {"kind": "expired", "plan": old.name, "plan_key": old.key, "at": account.plan_expired_at}
    if account.paid_until is not None and not spec(account.plan).is_free:
        from datetime import timedelta

        from core.audit import utcnow

        left = account.paid_until - utcnow()
        if left <= timedelta(days=5):
            return {"kind": "expiring", "plan": spec(account.plan).name, "plan_key": account.plan,
                    "at": account.paid_until, "days": max(left.days, 0)}
    return None


def product_plan(product_id: str, product_name: str = "") -> PlanSpec | None:
    """Plano do produto da Kiwify: KIWIFY_PRODUCT_PRO / KIWIFY_PRODUCT_AGENCIA (IDs separados por vírgula);
    sem configuração, tenta pelo nome do produto (ex.: "ShotPromo — Agência")."""
    for p in PLANS.values():
        ids = {i.strip() for i in os.getenv(f"KIWIFY_PRODUCT_{p.key.upper()}", "").split(",") if i.strip()}
        if product_id and product_id in ids:
            return p
    name = (product_name or "").lower()
    if "agência" in name or "agencia" in name:
        return PLANS["agencia"]
    if "pro" in name.split() or name.endswith(" pro") or "plano pro" in name:
        return PLANS["pro"]
    return None


def posts_today(session: Session, now: datetime, account_id: int) -> int:
    """Posts publicados hoje (horário de Brasília) pela conta — todos os bots juntos."""
    from core.tenancy import ALL_ACCOUNTS
    from models import OfferPost
    from offers.config import TZ

    day_start = now.astimezone(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return session.scalar(select(func.count()).select_from(OfferPost).where(
        OfferPost.account_id == account_id, OfferPost.posted_at >= day_start),
        execution_options={ALL_ACCOUNTS: True}) or 0


def quota(session: Session, plan: PlanSpec, now: datetime, account_id: int) -> dict:
    """{'used', 'limit', 'left', 'reached'} do limite diário de posts (limit None = sem limite)."""
    used = posts_today(session, now, account_id)
    if plan.daily_posts is None:
        return {"used": used, "limit": None, "left": None, "reached": False}
    left = max(plan.daily_posts - used, 0)
    return {"used": used, "limit": plan.daily_posts, "left": left, "reached": left == 0}
