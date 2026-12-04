"""LGPD do cliente da plataforma: cadastro mínimo, CPF/CNPJ protegido e aceite dos termos.

- Coletamos só o necessário para o contrato e a nota fiscal: nome, e-mail, telefone e CPF ou CNPJ.
  Dados de cartão e banco ficam no gateway (InfinitePay / Mercado Pago), nunca aqui.
- O CPF/CNPJ fica criptografado (Fernet). Para achar duplicados usamos um HMAC do número
  (não dá para voltar ao número a partir dele). Na tela aparece mascarado.
- Cada administrador aceita os Termos e a Política uma vez por versão (data, hora, IP e versão ficam
  registrados). A conta principal (dona da plataforma) não passa por isso.
"""
from __future__ import annotations

import hashlib
import hmac
import re

from config import settings
from core import settings_service
from models import Account, AdminUser

FIELDS = ("phone", "document", "terms")


class InvalidData(ValueError):
    pass


def digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def _cpf_ok(n: str) -> bool:
    if len(n) != 11 or n == n[0] * 11:
        return False
    for size in (9, 10):
        total = sum(int(n[i]) * (size + 1 - i) for i in range(size))
        if (total * 10 % 11) % 10 != int(n[size]):
            return False
    return True


def _cnpj_ok(n: str) -> bool:
    if len(n) != 14 or n == n[0] * 14:
        return False
    for size in (12, 13):
        weights = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2][13 - size:]
        total = sum(int(n[i]) * weights[i] for i in range(size))
        check = 11 - total % 11
        if (0 if check >= 10 else check) != int(n[size]):
            return False
    return True


def parse_document(raw: str) -> tuple[str, str]:
    """('cpf' | 'cnpj', só dígitos) — ou InvalidData."""
    n = digits(raw)
    if len(n) == 11 and _cpf_ok(n):
        return "cpf", n
    if len(n) == 14 and _cnpj_ok(n):
        return "cnpj", n
    raise InvalidData("CPF ou CNPJ inválido. Confira os números.")


def parse_phone(raw: str) -> str:
    """Celular/telefone do Brasil com DDD → +55DDNNNNNNNNN."""
    n = digits(raw)
    if n.startswith("55") and len(n) in (12, 13):
        n = n[2:]
    if len(n) not in (10, 11) or n[0] == "0":
        raise InvalidData("Telefone inválido. Use o DDD + número (ex.: 11 91234-5678).")
    return "+55" + n


def document_hash(number: str) -> str:
    key = hashlib.sha256(("document:" + settings.secret_key).encode()).digest()
    return hmac.new(key, number.encode(), hashlib.sha256).hexdigest()


def set_document(account: Account, raw: str) -> None:
    kind, number = parse_document(raw)
    account.document_kind = kind
    account.document_enc = settings_service.encrypt(number)
    account.document_hash = document_hash(number)


def document_number(account: Account) -> str:
    return settings_service.decrypt(account.document_enc) if account.document_enc else ""


def masked_document(account: Account) -> str:
    n = document_number(account)
    if account.document_kind == "cpf" and len(n) == 11:
        return f"***.{n[3:6]}.***-{n[9:]}"
    if account.document_kind == "cnpj" and len(n) == 14:
        return f"**.{n[2:5]}.***/{n[8:12]}-**"
    return ""


def masked_phone(phone: str | None) -> str:
    n = digits(phone)[2:] if phone else ""
    if len(n) < 10:
        return phone or ""
    return f"({n[:2]}) {n[2:-4]}-{n[-4:]}"


def terms_version() -> str:
    return settings.terms_version


def missing(admin: AdminUser, account: Account | None) -> list[str]:
    """O que falta no cadastro deste administrador (vazio = pode usar o painel/app)."""
    if account is None or account.is_platform or not settings.terms_version:
        return []
    out = []
    if not account.phone:
        out.append("phone")
    if not account.document_enc:
        out.append("document")
    if admin.terms_version != settings.terms_version:
        out.append("terms")
    return out


# --------------------------------------------------------------------------- #
# Pedido de exclusão da conta (site: Minha conta; app: POST /api/v1/account/delete-request)
# --------------------------------------------------------------------------- #
DELETION_PLATFORM = "A conta principal da plataforma não pode ser excluída por aqui."
DELETION_DENIED = "Senha incorreta (ou você não é o administrador principal da conta)."
DELETION_DONE = ("Pedido de exclusão registrado. A equipe confirma por e-mail em até 15 dias. Dados que a lei "
                 "obriga a guardar (como notas fiscais) ficam pelo prazo legal.")


class DeletionRefused(Exception):
    """code: "platform" (conta principal), "forbidden" (não é o administrador principal) ou "invalid_password"."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def request_deletion(admin: AdminUser, account: Account, password: str) -> bool:
    """Marca o pedido de exclusão (sem commit). Só o administrador principal, com a senha dele.
    Devolve True se o pedido é novo (False = já estava pedido)."""
    from admin.auth import verify_password
    from core.audit import utcnow

    if account.is_platform:
        raise DeletionRefused("platform", DELETION_PLATFORM)
    if not admin.is_superuser:
        raise DeletionRefused("forbidden", DELETION_DENIED)
    if not verify_password(admin.password_hash, password):
        raise DeletionRefused("invalid_password", DELETION_DENIED)
    if account.deletion_requested_at is None:
        account.deletion_requested_at = utcnow()
        return True
    return False


def cancel_deletion(admin: AdminUser, account: Account) -> bool:
    """Desfaz o pedido (sem commit). Só o administrador principal. True se havia pedido."""
    if admin.is_superuser and account.deletion_requested_at:
        account.deletion_requested_at = None
        return True
    return False
