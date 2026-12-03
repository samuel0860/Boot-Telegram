"""Saúde da plataforma para a equipe: só leitura do que já existe no banco (sem tabela nova).

Mostra, por cliente: fila parada, ciclos de busca falhando ou parados, lojas fora do ar (disjuntor), WhatsApp
caído e processos (bots) sem sinal de vida. Também gera os avisos para a equipe no Telegram
(`team_problems`), com o cooldown do alert_service.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from html import escape

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core import alert_service, settings_service, tenancy
from core.audit import utcnow
from core.tenancy import ALL_ACCOUNTS
from models import Account, OfferBot, OfferPost, OfferStatus, TargetChannel
from offers import bots as bot_service
from offers import collector, resilience

OPTS = {ALL_ACCOUNTS: True}
QUEUE_STALE_MIN = 30           # oferta na fila há mais que isso (com o bot ligado e canal ativo) = fila parada
WA_STALE = timedelta(minutes=20)   # estado do WhatsApp mais velho que isto não vale (o processo parou de checar)
STORES_DOWN_WINDOW = timedelta(minutes=30)
OFFERS_WAIT = 3                # ciclo "parado" = sem rodar há 3 intervalos


def _since(value: str | None, now: datetime) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def build(db: Session, now: datetime | None = None) -> dict:
    """Relatório de saúde de toda a plataforma. Chamar com `tenancy.unscoped()`."""
    now = now or utcnow()
    values = settings_service.get_all(db, tenancy.PRIMARY_ACCOUNT_ID)
    accounts = {a.id: a for a in db.scalars(select(Account), execution_options=OPTS)}
    bots = db.scalars(select(OfferBot).where(OfferBot.is_active.is_(True)).order_by(OfferBot.id),
                      execution_options=OPTS).all()
    queue = {r.bot_id: (r.n, r.oldest) for r in db.execute(
        select(OfferPost.bot_id, func.count().label("n"), func.min(OfferPost.queued_at).label("oldest"))
        .where(OfferPost.status == OfferStatus.QUEUED).group_by(OfferPost.bot_id), execution_options=OPTS)}

    def who(bot: OfferBot) -> dict:
        acct = accounts.get(bot.account_id)
        return {"bot_id": bot.id, "bot": bot.name, "account_id": bot.account_id, "account": acct.name if acct else None}

    stalled, failing, wa_down = [], [], []
    stores_down: dict[str, list[int]] = {}
    for bot in bots:
        cfg = bot_service.config_for(db, bot)
        has_tg = any(t.is_active and t.channel == TargetChannel.TELEGRAM for t in bot.targets)
        n, oldest = queue.get(bot.id, (0, None))
        if n and oldest is not None and has_tg and now - oldest > timedelta(minutes=QUEUE_STALE_MIN):
            stalled.append({**who(bot), "queued": n, "oldest_minutes": int((now - oldest).total_seconds() // 60)})

        last = collector.last_result(bot) or {}
        ran = bot_service.last_run(bot)
        late = cfg.sources_ready and ran is not None and now - ran > timedelta(minutes=cfg.interval_minutes * OFFERS_WAIT)
        if (last and not last.get("ok", True)) or late:
            failing.append({**who(bot), "summary": str(last.get("summary", ""))[:300],
                            "last_run_at": ran.isoformat() if ran else None,
                            "stuck": bool(late), "minutes_since": int((now - ran).total_seconds() // 60) if ran else None})
        if ran is not None and now - ran < STORES_DOWN_WINDOW:
            for key in last.get("stores_down") or []:
                stores_down.setdefault(key, []).append(bot.id)

        state = bot.state or {}
        checked = _since(state.get("wa_checked_at"), now)
        if cfg.wa_enabled and bot.wa_instance and checked and now - checked < WA_STALE and state.get("wa_state") != "open":
            wa_down.append({**who(bot), "state": state.get("wa_state") or "unknown", "checked_at": checked.isoformat()})

    offers_online = alert_service.bot_online(values, now, key=alert_service.OFFERS_HEARTBEAT)
    sales_online = alert_service.bot_online(values, now, key=alert_service.SALES_PROCESS_HEARTBEAT)
    issues = len(stalled) + len(failing) + len(wa_down) + len(stores_down) + (0 if offers_online else 1)
    return {
        "generated_at": now.isoformat(),
        "status": "fail" if not offers_online else "warn" if issues else "ok",
        "processes": {"offers": {"online": offers_online, "last_beat": values.get(alert_service.OFFERS_HEARTBEAT) or None},
                      "sales": {"online": sales_online, "last_beat": values.get(alert_service.SALES_PROCESS_HEARTBEAT) or None}},
        "stores_down": [{"store": k, "name": resilience.name_of(k), "bots": ids} for k, ids in sorted(stores_down.items())],
        "stalled_queues": stalled,
        "failing_cycles": failing,
        "whatsapp_down": wa_down,
        "totals": {"active_bots": len(bots), "accounts": len(accounts), "issues": issues},
    }


def team_problems(report: dict) -> list[tuple[str, str]]:
    """(chave, mensagem) para o alert_service.alerts_to_send: aviso à equipe antes de o cliente reclamar."""
    out: list[tuple[str, str]] = []
    if not report["processes"]["offers"]["online"]:
        out.append(("offers_process", "🚨 <b>Módulo de ofertas sem sinal de vida</b> — nenhum bot está publicando."))
    for s in report["stores_down"]:
        out.append((f"store_{s['store']}", f"🛑 <b>{escape(s['name'])}</b> fora do ar para {len(s['bots'])} bot(s). "
                                           "O disjuntor pausou só essa loja; as outras seguem."))
    for q in report["stalled_queues"]:
        out.append((f"queue_{q['bot_id']}", f"⏳ Fila parada: <b>{escape(q['bot'])}</b> ({escape(q['account'] or '?')}) "
                                            f"tem {q['queued']} oferta(s) esperando há {q['oldest_minutes']} min."))
    for f in report["failing_cycles"]:
        why = "não roda há " + str(f["minutes_since"]) + " min" if f["stuck"] else "a busca está falhando"
        out.append((f"cycle_{f['bot_id']}", f"⚠️ <b>{escape(f['bot'])}</b> ({escape(f['account'] or '?')}): {why}.\n"
                                            f"{escape(f['summary'])[:200]}"))
    for w in report["whatsapp_down"]:
        out.append((f"wa_{w['bot_id']}", f"📵 WhatsApp caído: <b>{escape(w['bot'])}</b> ({escape(w['account'] or '?')}) — "
                                          f"estado {escape(str(w['state']))}."))
    return out
