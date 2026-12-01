"""Cadastro público (site e app): o cliente cria a própria conta e começa no plano Grátis.

Já pede tudo o que a LGPD/nota fiscal exigem (nome, e-mail, celular, CPF ou CNPJ) e registra o aceite
dos termos. O CPF/CNPJ só pode ter UMA conta (evita contas grátis repetidas). Com Google ou Apple, a
senha não é usada (entra sempre pelo Google/Apple; dá para criar uma senha depois em Minha conta).
"""
from __future__ import annotations

import re
import secrets
from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from admin.auth import hash_password, validate_password_strength
from core import lgpd, plans
from core.audit import log_event, utcnow
from core.tenancy import ALL_ACCOUNTS
from models import AccessLog, Account, AdminUser

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_PER_IP_HOUR = 5
OPTS = {ALL_ACCOUNTS: True}


class SignupError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__(" ".join(errors))
        self.errors = errors


def create_account(session: Session, *, name: str, email: str, phone: str, document: str, password: str | None,
                   accept_terms: bool, ip: str | None, google=None, apple=None) -> AdminUser:
    """Cria conta (plano Grátis) + administrador. Faz commit. Erros de validação: SignupError."""
    errors: list[str] = []
    social = google or apple
    email = (social.email if social else email).strip().lower()
    name = name.strip() or (social.name if social else "")
    if len(name) < 2:
        errors.append("Informe seu nome completo ou a razão social.")
    if apple is not None and not email:
        errors.append("A Apple não informou o seu e-mail. Tente de novo ou crie a conta com e-mail e senha.")
    elif not EMAIL_RE.match(email) or len(email) > 255:
        errors.append("E-mail inválido.")
    if social is None:
        try:
            validate_password_strength(password or "")
        except ValueError as exc:
            errors.append(str(exc))
    account = Account(name=name[:120], email=email, plan=plans.DEFAULT_PLAN)
    try:
        account.phone = lgpd.parse_phone(phone)
    except lgpd.InvalidData as exc:
        errors.append(str(exc))
    try:
        lgpd.set_document(account, document)
    except lgpd.InvalidData as exc:
        errors.append(str(exc))
    if not accept_terms:
        errors.append("Para criar a conta, aceite os Termos de Uso e a Política de Privacidade.")
    if errors:
        raise SignupError(errors)

    since = utcnow() - timedelta(hours=1)
    if ip and (session.scalar(select(func.count(AccessLog.id)).where(
            AccessLog.action == "account_signup", AccessLog.ip_address == ip, AccessLog.created_at > since),
            execution_options=OPTS) or 0) >= MAX_PER_IP_HOUR:
        raise SignupError(["Muitos cadastros a partir desta conexão. Tente de novo mais tarde."])
    taken = session.scalar(select(AdminUser.id).where(or_(func.lower(AdminUser.username) == email,
                                                          func.lower(AdminUser.email) == email)),
                           execution_options=OPTS)
    if taken or session.scalar(select(Account.id).where(func.lower(Account.email) == email)):
        raise SignupError(["Já existe uma conta com este e-mail. Entre com ele ou recupere o acesso."])
    if session.scalar(select(Account.id).where(Account.document_hash == account.document_hash)):
        raise SignupError(["Já existe uma conta com este CPF/CNPJ. Entre com ela (cada documento tem uma conta)."])
    if google is not None and session.scalar(select(AdminUser.id).where(AdminUser.google_sub == google.sub),
                                             execution_options=OPTS):
        raise SignupError(["Esta conta Google já tem acesso. Entre com o Google."])
    if apple is not None and session.scalar(select(AdminUser.id).where(AdminUser.apple_sub == apple.sub),
                                            execution_options=OPTS):
        raise SignupError(["Esta conta Apple já tem acesso. Entre com a Apple."])

    session.add(account)
    session.flush()
    now = utcnow()
    admin = AdminUser(account_id=account.id, username=email[:64], email=email, is_superuser=True,
                      password_hash=hash_password(password) if social is None
                      else hash_password("Gx-" + secrets.token_urlsafe(32)),
                      terms_version=lgpd.terms_version() or None, terms_accepted_at=now, terms_ip=ip,
                      google_sub=google.sub if google else None, google_email=google.email if google else None,
                      apple_sub=apple.sub if apple else None, apple_email=apple.email if apple else None)
    session.add(admin)
    session.flush()
    log_event(session, "account_signup", admin_user_id=admin.id, ip_address=ip, account_created=account.id,
              method="google" if google else "apple" if apple else "senha", terms_version=admin.terms_version)
    session.commit()
    welcome(admin.email, account.name)
    return admin


def welcome(email: str, name: str, password: str | None = None) -> None:
    from config import settings
    from core import mailer

    first = (name or "").split(" ")[0]
    lines = [f"Olá{', ' + first if first else ''}! Sua conta no {settings.app_name} está pronta.",
             "Você começou no plano <b>Grátis</b> (1 bot no Telegram, 3 posts por dia). Quando quiser posts sem "
             "limite e WhatsApp, assine o Pro em <b>Meu plano</b> — vale no site e no app."
             if password is None else "Seu plano já está ativo.",
             "Primeiro passo: crie o seu bot de ofertas e siga o Fluxo — cada bloco mostra o que falta."]
    if password:
        lines.insert(1, f"Entre com o e-mail <b>{email}</b> e a senha provisória <b>{password}</b>. "
                        "Troque a senha em Minha conta depois do primeiro acesso.")
    mailer.send(email, f"Bem-vindo ao {settings.app_name}", "Sua conta está pronta", lines,
                ("Abrir o painel", f"{settings.public_base_url}/admin/"))
