"""Primeiros passos do cliente novo: "Faltam X de N para seu bot começar a postar".

Uma função só, usada pelo Dashboard do painel (e com o mesmo critério do app):
- sem nenhum bot: criar o bot, conectar uma loja, token do Telegram, canal/grupo e ligar o bot;
- com bots: usa o checklist `setup` do bot mais adiantado (só os passos obrigatórios; o WhatsApp opcional
  não conta). Some quando algum bot já tem tudo pronto (inclusive ligado).
Os passos têm `key` estável (`create_bot`, `store`, `telegram_token`, `telegram_target`, `whatsapp`, `active`).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from core.audit import utcnow
from models import OfferBot

BOTS_URL = "/admin/offers/bots"
STORES_URL = "/admin/offers/settings"


@dataclass
class OnboardingStep:
    key: str
    label: str
    done: bool
    href: str


@dataclass
class Onboarding:
    steps: list[OnboardingStep] = field(default_factory=list)
    bot_id: int | None = None

    @property
    def total(self) -> int:
        return len(self.steps)

    @property
    def done(self) -> int:
        return sum(1 for s in self.steps if s.done)

    @property
    def missing(self) -> int:
        return self.total - self.done

    @property
    def percent(self) -> int:
        """Em múltiplos de 10 (as classes `w-NN` da barra de progresso)."""
        return int(round(self.done / self.total * 10)) * 10 if self.total else 0

    @property
    def next(self) -> OnboardingStep | None:
        return next((s for s in self.steps if not s.done), None)


def _fresh() -> Onboarding:
    return Onboarding(steps=[
        OnboardingStep("create_bot", "Criar seu primeiro bot", False, BOTS_URL),
        OnboardingStep("store", "Conectar uma loja", False, STORES_URL),
        OnboardingStep("telegram_token", "Token do Telegram", False, BOTS_URL),
        OnboardingStep("telegram_target", "Canal ou grupo do Telegram", False, BOTS_URL),
        OnboardingStep("active", "Ligar o bot", False, BOTS_URL),
    ])


def build(overviews: list) -> Onboarding | None:
    """`overviews`: lista de `overview.BotOverview` da conta. None = nada a mostrar (tudo pronto)."""
    if not overviews:
        return _fresh()

    def required(ov) -> list:
        return [s for s in ov.steps if not s.optional]

    with_steps = [ov for ov in overviews if required(ov)]
    if not with_steps:
        return None

    def progress(ov) -> float:
        req = required(ov)
        return sum(1 for s in req if s.done) / len(req)

    if any(progress(ov) >= 1 for ov in with_steps):
        return None
    best = max(with_steps, key=progress)
    steps = []
    for s in required(best):
        # o passo da loja leva às credenciais da conta (Lojas e APIs); os demais, à aba certa do bot
        href = STORES_URL if s.key == "store" else s.href
        steps.append(OnboardingStep(s.key, s.label, s.done, href))
    return Onboarding(steps=steps, bot_id=best.bot.id)


def for_account(db: Session) -> Onboarding | None:
    """Lê os bots da conta da vez (o ORM já filtra pela conta) e monta o assistente."""
    from core import alert_service, settings_service
    from offers import bots as bot_service
    from offers import collector, overview

    bots = db.scalars(select(OfferBot).options(selectinload(OfferBot.targets)).order_by(OfferBot.id)).all()
    if not bots:
        return _fresh()
    online = alert_service.bot_online(settings_service.get_all(db), key=alert_service.OFFERS_HEARTBEAT)
    now = utcnow()
    return build([overview.build(b, bot_service.config_for(db, b), collector.stats(b.id), online, now)
                  for b in bots])
