"""Configuração central do projeto.

Todas as configurações vêm de variáveis de ambiente (arquivo .env carregado
com python-dotenv). Variáveis já definidas no ambiente (ex.: pelo Docker
Compose) têm prioridade sobre o .env.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=False)


class ConfigError(RuntimeError):
    """Configuração obrigatória ausente ou inválida."""


def _str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "sim"}


def _int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ConfigError(f"Variável {name} deve ser um número inteiro") from exc


def _int_list(name: str) -> frozenset[int]:
    raw = _str(name)
    if not raw:
        return frozenset()
    try:
        return frozenset(int(item) for item in raw.replace(";", ",").split(",") if item.strip())
    except ValueError as exc:
        raise ConfigError(f"Variável {name} deve conter IDs numéricos separados por vírgula") from exc


@dataclass(frozen=True)
class Settings:
    # Aplicação
    app_env: str = field(default_factory=lambda: _str("APP_ENV", "development").lower())
    log_level: str = field(default_factory=lambda: _str("LOG_LEVEL", "INFO").upper())
    secret_key: str = field(default_factory=lambda: _str("SECRET_KEY"))
    public_base_url: str = field(default_factory=lambda: _str("PUBLIC_BASE_URL").rstrip("/"))
    display_timezone: str = field(default_factory=lambda: _str("DISPLAY_TIMEZONE", "America/Sao_Paulo"))

    # Banco de dados
    database_url: str = field(default_factory=lambda: _str("DATABASE_URL"))
    sql_echo: bool = field(default_factory=lambda: _bool("SQL_ECHO"))
    db_pool_size: int = field(default_factory=lambda: _int("DB_POOL_SIZE", 5))
    db_max_overflow: int = field(default_factory=lambda: _int("DB_MAX_OVERFLOW", 10))

    # Telegram
    # Nome do produto exibido no painel, no login e no app instalado
    app_name: str = field(default_factory=lambda: _str("APP_NAME", "ShotPromo"))
    telegram_bot_token: str = field(default_factory=lambda: _str("TELEGRAM_BOT_TOKEN"))
    telegram_bot_username: str = field(default_factory=lambda: _str("TELEGRAM_BOT_USERNAME").lstrip("@"))
    telegram_start_param: str = field(default_factory=lambda: _str("TELEGRAM_START_PARAM", "tiktok"))
    support_contact: str = field(default_factory=lambda: _str("SUPPORT_CONTACT"))
    admin_telegram_ids: frozenset[int] = field(default_factory=lambda: _int_list("ADMIN_TELEGRAM_IDS"))
    invite_link_ttl_hours: int = field(default_factory=lambda: _int("INVITE_LINK_TTL_HOURS", 24))
    expiry_reminder_days: int = field(default_factory=lambda: _int("EXPIRY_REMINDER_DAYS", 3))
    delivery_max_attempts: int = field(default_factory=lambda: _int("DELIVERY_MAX_ATTEMPTS", 5))

    # Pagamentos do MÓDULO DE VENDAS — gateway usado para cobrar (sales/gateways/)
    payment_gateway: str = field(default_factory=lambda: _str("PAYMENT_GATEWAY", "mercadopago").lower())
    # Mercado Pago (PIX)
    mp_access_token: str = field(default_factory=lambda: _str("MP_ACCESS_TOKEN"))
    mp_webhook_secret: str = field(default_factory=lambda: _str("MP_WEBHOOK_SECRET"))
    mp_api_base: str = field(default_factory=lambda: _str("MP_API_BASE", "https://api.mercadopago.com").rstrip("/"))
    pix_expiration_minutes: int = field(default_factory=lambda: _int("PIX_EXPIRATION_MINUTES", 30))
    payer_email_domain: str = field(default_factory=lambda: _str("PAYER_EMAIL_DOMAIN", "example.com"))
    currency: str = field(default_factory=lambda: _str("CURRENCY", "BRL").upper())
    max_orders_per_10min: int = field(default_factory=lambda: _int("MAX_ORDERS_PER_10MIN", 5))

    # Página inicial (o link da bio do TikTok aponta para ela)
    landing_title: str = field(default_factory=lambda: _str("LANDING_TITLE", "Conteúdo exclusivo no Telegram"))
    landing_subtitle: str = field(default_factory=lambda: _str(
        "LANDING_SUBTITLE", "Escolha seu acesso, pague por PIX e receba na hora — tudo automático, direto no Telegram."))

    # Funil de vendas
    # Minutos após o PIX expirar para mandar "quer gerar outro?" (0 = não manda)
    recovery_delay_minutes: int = field(default_factory=lambda: _int("RECOVERY_DELAY_MINUTES", 10))
    # Depois da entrega, oferecer um plano maior (uma vez por pedido)
    upsell_enabled: bool = field(default_factory=lambda: _bool("UPSELL_ENABLED", True))

    # LGPD — retenção de registros técnicos (dias; 0 = guardar para sempre)
    log_retention_days: int = field(default_factory=lambda: _int("LOG_RETENTION_DAYS", 365))
    # Registros "de rotina" do Histórico (ciclos de busca, ofertas postadas...): ficam só este tempo
    noisy_log_retention_days: int = field(default_factory=lambda: _int("NOISY_LOG_RETENTION_DAYS", 1))
    webhook_retention_days: int = field(default_factory=lambda: _int("WEBHOOK_RETENTION_DAYS", 180))
    privacy_contact: str = field(default_factory=lambda: _str("PRIVACY_CONTACT"))

    # WhatsApp (Evolution API)
    evolution_api_url: str = field(default_factory=lambda: _str("EVOLUTION_API_URL", "http://localhost:8080").rstrip("/"))
    evolution_api_key: str = field(default_factory=lambda: _str("EVOLUTION_API_KEY"))

    # Avisar os administradores no Telegram quando ocorrer um erro (0 desliga)
    error_reports: bool = field(default_factory=lambda: _bool("ERROR_REPORTS", True))

    # Entrar com Google (site e app). Crie em console.cloud.google.com > Credenciais > ID do cliente OAuth.
    # GOOGLE_CLIENT_ID/SECRET: cliente do tipo "Aplicativo da Web" (redireciona para
    # <PUBLIC_BASE_URL>/admin/login/google/callback). GOOGLE_APP_CLIENT_IDS: IDs dos clientes Android/iOS
    # do app Flutter, separados por vírgula (o app manda o id_token e o servidor confere).
    google_client_id: str = field(default_factory=lambda: _str("GOOGLE_CLIENT_ID"))
    google_client_secret: str = field(default_factory=lambda: _str("GOOGLE_CLIENT_SECRET"))
    google_app_client_ids: tuple[str, ...] = field(default_factory=lambda: tuple(
        c.strip() for c in _str("GOOGLE_APP_CLIENT_IDS").split(",") if c.strip()))

    # Entrar com Apple (app iOS). APPLE_CLIENT_IDS: "aud" aceitos no identity_token, separados por vírgula
    # (no app nativo é o bundle, ex.: br.com.raizdev.achadinhopro). Vazio desliga o login com Apple.
    apple_client_ids: tuple[str, ...] = field(default_factory=lambda: tuple(
        c.strip() for c in _str("APPLE_CLIENT_IDS").split(",") if c.strip()))

    # LGPD: versão dos Termos de Uso/Política em vigor. Mudou o texto? Troque a data e todos aceitam de novo.
    # Vazio desliga o pedido de cadastro/aceite (só para testes).
    terms_version: str = field(default_factory=lambda: _str("TERMS_VERSION", "2026-12-01"))
    # Dados da empresa nos Termos (quem presta o serviço)
    company_name: str = field(default_factory=lambda: _str("COMPANY_NAME"))
    company_document: str = field(default_factory=lambda: _str("COMPANY_DOCUMENT"))

    # E-mail (SMTP) — recuperação de senha, boas-vindas e acesso após a compra.
    # Brevo: smtp-relay.brevo.com, porta 587, usuário = login SMTP da Brevo, senha = chave SMTP.
    smtp_host: str = field(default_factory=lambda: _str("SMTP_HOST"))
    smtp_port: int = field(default_factory=lambda: _int("SMTP_PORT", 587))
    smtp_user: str = field(default_factory=lambda: _str("SMTP_USER"))
    smtp_password: str = field(default_factory=lambda: _str("SMTP_PASSWORD"))
    mail_from: str = field(default_factory=lambda: _str("MAIL_FROM"))   # ex.: ShotPromo <nao-responda@seudominio>

    # Endereço do painel por cliente: /admin/<código>/... (só discrição, não é segurança). Desligue com ADMIN_PATH_CODE=0.
    admin_path_code: bool = field(default_factory=lambda: _bool("ADMIN_PATH_CODE", True))

    # InfinitePay (checkout avulso dos planos: cada pagamento vale PLAN_PERIOD_DAYS dias; não há cobrança recorrente).
    # INFINITEPAY_HANDLE = InfiniteTag sem o "$". O aviso de pagamento (webhook, SEM assinatura) vai para
    # <PUBLIC_BASE_URL>/webhooks/infinitepay/<INFINITEPAY_WEBHOOK_PATH> e é sempre conferido na API antes de liberar o plano.
    infinitepay_handle: str = field(default_factory=lambda: _str("INFINITEPAY_HANDLE").lstrip("$"))
    infinitepay_api_key: str = field(default_factory=lambda: _str("INFINITEPAY_API_KEY"))
    infinitepay_webhook_path: str = field(default_factory=lambda: _str("INFINITEPAY_WEBHOOK_PATH"))
    plan_period_days: int = field(default_factory=lambda: _int("PLAN_PERIOD_DAYS", 30))

    # App (API /api/v1): validade do acesso de cada aparelho
    api_token_days: int = field(default_factory=lambda: _int("API_TOKEN_DAYS", 60))
    # Push do app (Firebase Cloud Messaging). Vazio = desligado: tudo segue funcionando, só sem push.
    firebase_credentials_file: str = field(default_factory=lambda: _str("FIREBASE_CREDENTIALS_FILE"))
    # App: valores iniciais de GET /api/v1/app/config (a equipe da plataforma muda depois em
    # Clientes da plataforma → Aplicativo, sem reiniciar nada)
    app_min_version: str = field(default_factory=lambda: _str("APP_MIN_VERSION", "1.0.0"))
    app_latest_version: str = field(default_factory=lambda: _str("APP_LATEST_VERSION", "1.0.0"))
    app_store_android: str = field(default_factory=lambda: _str(
        "APP_STORE_ANDROID", "https://play.google.com/store/apps/details?id=br.com.raizdev.achadinhopro"))
    app_store_ios: str = field(default_factory=lambda: _str("APP_STORE_IOS"))

    # Painel administrativo
    session_max_age_seconds: int = field(default_factory=lambda: _int("SESSION_MAX_AGE_SECONDS", 8 * 3600))
    admin_max_failed_logins: int = field(default_factory=lambda: _int("ADMIN_MAX_FAILED_LOGINS", 5))
    admin_lockout_minutes: int = field(default_factory=lambda: _int("ADMIN_LOCKOUT_MINUTES", 15))

    @property
    def mail_enabled(self) -> bool:
        return bool(self.smtp_host and self.mail_from)

    @property
    def google_login_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret and self.public_base_url)

    @property
    def google_audiences(self) -> frozenset[str]:
        return frozenset(a for a in (self.google_client_id, *self.google_app_client_ids) if a)

    @property
    def apple_login_enabled(self) -> bool:
        return bool(self.apple_client_ids)

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def session_cookie_secure(self) -> bool:
        return _bool("SESSION_COOKIE_SECURE", self.is_production)

    @property
    def telegram_link(self) -> str:
        """Link público do bot usado pela página inicial."""
        if not self.telegram_bot_username:
            return "#"
        link = f"https://t.me/{quote(self.telegram_bot_username)}"
        if self.telegram_start_param:
            link += f"?start={quote(self.telegram_start_param)}"
        return link

    @property
    def payments_configured(self) -> bool:
        return bool(self.mp_access_token) if self.payment_gateway == "mercadopago" else False

    @property
    def payment_gateway_label(self) -> str:
        return {"mercadopago": "Mercado Pago"}.get(self.payment_gateway, self.payment_gateway)

    @property
    def webhook_url(self) -> str | None:
        if self.public_base_url.startswith("https://"):
            return f"{self.public_base_url}/webhooks/mercadopago"
        return None

    # ---- Validações por processo ----
    def require_database(self) -> None:
        if not self.database_url:
            raise ConfigError("DATABASE_URL não definida. Copie .env.example para .env e configure.")
        if not self.database_url.startswith("postgresql"):
            raise ConfigError("DATABASE_URL deve apontar para PostgreSQL (postgresql+psycopg://...). SQLite não é suportado.")

    def require_web(self) -> None:
        self.require_database()
        if len(self.secret_key) < 32:
            raise ConfigError("SECRET_KEY deve ter pelo menos 32 caracteres (gere com: openssl rand -hex 32).")
        if self.is_production and not self.mp_webhook_secret:
            raise ConfigError("MP_WEBHOOK_SECRET é obrigatório em produção.")

    def require_bot(self) -> None:
        self.require_database()
        if not self.telegram_bot_token:
            raise ConfigError("TELEGRAM_BOT_TOKEN não definido.")


settings = Settings()


def configure_logging() -> None:
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-8s [%(name)s] %(message)s",
    )
    # Evita que o token do bot apareça em logs de requisições HTTP.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    # Jobs periódicos rodam a cada 10 s; só registra avisos/erros deles.
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
