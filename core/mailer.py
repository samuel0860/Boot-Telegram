"""Envio de e-mails (SMTP). Sem SMTP configurado, o e-mail é só registrado no log (não quebra o fluxo).

Os testes trocam `send` por uma caixa de saída em memória (OUTBOX).
"""
from __future__ import annotations

import html
import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid

from config import settings

logger = logging.getLogger("mailer")
OUTBOX: list[EmailMessage] | None = None    # testes: lista = guarda aqui em vez de enviar


def _html(title: str, paragraphs: list[str], button: tuple[str, str] | None) -> str:
    body = "".join(f'<p style="margin:0 0 14px;line-height:1.55">{p}</p>' for p in paragraphs)
    btn = (f'<p style="margin:22px 0"><a href="{html.escape(button[1])}" style="background:#5b47f5;color:#fff;'
           f'padding:12px 22px;border-radius:10px;text-decoration:none;font-weight:600">{html.escape(button[0])}</a></p>'
           if button else "")
    return (f'<div style="font-family:Inter,Arial,sans-serif;max-width:520px;margin:0 auto;padding:24px;color:#111827">'
            f'<p style="font-weight:700;color:#5b47f5;margin:0 0 18px">{html.escape(settings.app_name)}</p>'
            f'<h1 style="font-size:20px;margin:0 0 16px">{html.escape(title)}</h1>{body}{btn}'
            f'<p style="color:#6b7280;font-size:12px;margin-top:28px">Você recebeu este e-mail porque tem uma conta no '
            f'{html.escape(settings.app_name)}.</p></div>')


def send(to: str, subject: str, title: str, paragraphs: list[str], button: tuple[str, str] | None = None) -> bool:
    """paragraphs: textos (podem ter <b>); button: (texto, link). Retorna True se enviou/registrou."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = settings.mail_from or f"{settings.app_name} <nao-responda@localhost>"
    msg["To"] = to
    msg["Message-ID"] = make_msgid()
    plain = "\n\n".join(html.unescape(p.replace("<b>", "").replace("</b>", "")) for p in paragraphs)
    if button:
        plain += f"\n\n{button[0]}: {button[1]}"
    msg.set_content(plain)
    msg.add_alternative(_html(title, paragraphs, button), subtype="html")
    if OUTBOX is not None:
        OUTBOX.append(msg)
        return True
    if not settings.mail_enabled:
        logger.warning("SMTP não configurado: e-mail '%s' para %s não foi enviado.", subject, to)
        return False
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(msg)
        return True
    except (OSError, smtplib.SMTPException):
        logger.exception("Falha ao enviar e-mail '%s' para %s", subject, to)
        return False
