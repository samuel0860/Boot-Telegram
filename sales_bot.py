"""MÓDULO DE VENDAS — roda o bot de vendas de TODAS as contas (planos, PIX, entrega, assinaturas).

Execução:  python sales_bot.py

Cada cliente cadastra no painel (Vendas › Bot de vendas) o token do próprio bot e o próprio
Mercado Pago. A cada SYNC_EVERY segundos este processo liga/desliga os bots conforme o painel
(token novo, trocado ou removido, conta suspensa, plano sem bot de vendas). Cada bot trabalha
DENTRO da conta dona dele: tudo o que ele lê e grava fica naquela conta.

Os handlers ficam no pacote sales/bot/:
  common.py  teclados e utilidades     sales.py   menu, planos, cupons e PIX
  router.py  botões (callback_data)    admin.py   ferramentas dos administradores
  groups.py  entrada em grupos         jobs.py    rotinas periódicas
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import logging

from sqlalchemy import select
from telegram import BotCommand, Update
from telegram.constants import ChatType
from telegram.error import Forbidden, InvalidToken, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import configure_logging, settings
from core import alert_service, error_reporter, plans, settings_service, tenancy
from database import check_connection, session_scope
from models import Account, AccountStatus
from sales import account_config
from sales.bot import admin, groups, jobs, sales
from sales.bot.router import on_callback

logger = logging.getLogger("bot")
SYNC_EVERY = 30


class AccountApplication(Application):
    """Application de UMA conta: cada atualização do Telegram é tratada dentro da conta dona do bot."""

    def __init__(self, *, account_id: int, **kwargs):
        super().__init__(**kwargs)
        self.account_id = account_id

    async def process_update(self, update: object) -> None:
        with tenancy.use_account(self.account_id):
            await super().process_update(update)


def scoped_job(fn):
    """Rotina periódica rodando dentro da conta do bot."""
    @functools.wraps(fn)
    async def wrapper(context: ContextTypes.DEFAULT_TYPE) -> None:
        with tenancy.use_account(context.application.account_id):
            await fn(context)
    return wrapper


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Erro ao processar update", exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat and update.effective_chat.type == ChatType.PRIVATE:
        try:
            await update.effective_chat.send_message("⚠️ Ocorreu um erro inesperado. Tente novamente em instantes.")
        except TelegramError:
            pass


async def post_init(app: Application) -> None:
    try:
        await app.bot.set_my_commands(
            [
                BotCommand("start", "Menu principal"),
                BotCommand("planos", "Ver planos e preços"),
                BotCommand("cupom", "Usar cupom de desconto"),
                BotCommand("meusacessos", "Meus acessos"),
                BotCommand("suporte", "Falar com o suporte"),
            ]
        )
    except TelegramError as exc:      # o menu de comandos é opcional: não impede o bot de funcionar
        logger.warning("Bot de vendas da conta %s: não consegui definir os comandos (%s)", app.account_id, exc)
    me = app.bot

    def _save():
        with session_scope() as s:
            settings_service.set_values(s, {"sales_bot_username": me.username or "", "sales_bot_id": str(me.id)},
                                        account_id=app.account_id)
    await asyncio.to_thread(_save)
    logger.info("Bot de vendas da conta %s iniciado como @%s", app.account_id, me.username)


def build_application(token: str, account_id: int = tenancy.PRIMARY_ACCOUNT_ID) -> Application:
    app = (ApplicationBuilder().token(token).post_init(post_init)
           .application_class(AccountApplication, kwargs={"account_id": account_id}).build())

    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("start", sales.start, filters=private))
    app.add_handler(CommandHandler(["help", "ajuda"], sales.help_cmd, filters=private))
    app.add_handler(CommandHandler("planos", sales.cmd_plans, filters=private))
    app.add_handler(CommandHandler("meusacessos", sales.cmd_access, filters=private))
    app.add_handler(CommandHandler("suporte", sales.cmd_support, filters=private))
    app.add_handler(CommandHandler("cupom", sales.cmd_coupon, filters=private))
    app.add_handler(CommandHandler("chatid", admin.admin_chat_id, filters=filters.ChatType.GROUPS | private))
    app.add_handler(CommandHandler("id", admin.cmd_id, filters=private))
    app.add_handler(CommandHandler("vincular", admin.cmd_vincular, filters=private))
    app.add_handler(CommandHandler("resumo", admin.cmd_resumo, filters=private))
    app.add_handler(CommandHandler("status", admin.cmd_status, filters=private))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, admin.channel_post_chat_id))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(ChatMemberHandler(groups.on_chat_member, ChatMemberHandler.CHAT_MEMBER))
    # Ferramentas de admin (a permissão é verificada dentro de cada handler)
    app.add_handler(MessageHandler(private & filters.FORWARDED, admin.admin_forwarded))
    app.add_handler(MessageHandler(private & (filters.Document.ALL | filters.PHOTO | filters.VIDEO), admin.admin_file_id))
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, sales.fallback_text))
    app.add_error_handler(on_error)

    jq = app.job_queue
    jq.run_repeating(scoped_job(jobs.job_deliveries), interval=10, first=5, name="deliveries")
    jq.run_repeating(scoped_job(jobs.job_reconcile), interval=120, first=30, name="reconcile")
    jq.run_repeating(scoped_job(jobs.job_expirations), interval=300, first=20, name="expirations")
    jq.run_repeating(scoped_job(jobs.job_recoveries), interval=120, first=40, name="pix_recovery")
    jq.run_repeating(scoped_job(jobs.job_health), interval=60, first=10, name="health")
    if account_id == tenancy.PRIMARY_ACCOUNT_ID:
        # rotinas da plataforma: uma vez só, no bot da conta principal
        jq.run_repeating(scoped_job(jobs.job_retention), interval=6 * 3600, first=300, name="retention")
        if settings.error_reports:
            jq.run_repeating(scoped_job(jobs.job_errors), interval=60, first=60, name="errors")
    return app


def eligible_accounts() -> list[tuple[int, str]]:
    """(conta, token) de quem pode ter o bot de vendas ligado agora."""
    out = []
    with tenancy.unscoped(), session_scope() as s:
        accounts = s.scalars(select(Account).where(Account.status == AccountStatus.ACTIVE)).all()
        for acc in accounts:
            if not (acc.is_platform or plans.for_account(acc).sales_bot):
                continue
            cfg = account_config.for_account(s, acc.id)
            if cfg.bot_ready:
                out.append((acc.id, cfg.bot_token))
    return out


class SalesRuntime:
    def __init__(self, app_factory=build_application):
        self.app_factory = app_factory
        self.apps: dict[int, tuple[str, Application | None]] = {}   # conta -> (hash do token, app)

    async def _start(self, account_id: int, token: str) -> tuple[Application | None, bool]:
        """(app, tentar_de_novo). Token recusado: espera o cliente trocar. Falha passageira
        (rede, limite do Telegram): tenta de novo no próximo ciclo."""
        app = self.app_factory(token, account_id)
        try:
            await app.initialize()
            if app.post_init:
                await app.post_init(app)
            await app.start()
            await app.updater.start_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)
            return app, False
        except (InvalidToken, Forbidden) as exc:
            logger.error("Bot de vendas da conta %s: token recusado pelo Telegram (%s)", account_id, exc)
            await self._stop(app)
            return None, False
        except TelegramError as exc:
            logger.warning("Bot de vendas da conta %s: falha ao ligar, tento de novo (%s)", account_id, exc)
            await self._stop(app)
            return None, True

    async def _stop(self, app: Application | None) -> None:
        if app is None:
            return
        try:
            if app.updater and app.updater.running:
                await app.updater.stop()
            if app.running:
                await app.stop()
            await app.shutdown()
        except Exception:  # noqa: BLE001
            logger.warning("Erro ao desligar um bot de vendas", exc_info=True)

    async def sync(self) -> None:
        wanted = dict(await asyncio.to_thread(eligible_accounts))
        for account_id in list(self.apps):
            if account_id not in wanted:
                _, app = self.apps.pop(account_id)
                await self._stop(app)
                logger.info("Bot de vendas da conta %s desligado", account_id)
        for account_id, token in wanted.items():
            digest = hashlib.sha256(token.encode()).hexdigest()
            current = self.apps.get(account_id)
            if current and current[0] == digest:
                continue
            if current:
                await self._stop(current[1])
            app, retry = await self._start(account_id, token)
            if retry:
                self.apps.pop(account_id, None)        # tenta de novo no próximo ciclo
            else:
                # token recusado fica registrado (app None) e só tenta de novo quando o token mudar
                self.apps[account_id] = (digest, app)

    async def run_forever(self) -> None:
        logger.info("Módulo de vendas iniciado (um bot por conta)")
        try:
            while True:
                try:
                    await self.sync()
                    await asyncio.to_thread(alert_service.heartbeat, alert_service.SALES_PROCESS_HEARTBEAT)
                except Exception:  # noqa: BLE001
                    logger.exception("Erro ao sincronizar os bots de vendas")
                await asyncio.sleep(SYNC_EVERY)
        finally:
            for _, app in self.apps.values():
                await self._stop(app)


def main() -> None:
    configure_logging()
    settings.require_database()
    if settings.error_reports:
        error_reporter.install("bot de vendas")
    if not check_connection():
        raise SystemExit("Não foi possível conectar ao PostgreSQL. Verifique DATABASE_URL.")
    asyncio.run(SalesRuntime().run_forever())


if __name__ == "__main__":
    main()
