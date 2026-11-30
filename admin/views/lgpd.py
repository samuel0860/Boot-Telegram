"""LGPD do cliente: completar o cadastro + aceitar os termos, meus dados, baixar dados e pedir exclusão."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from admin.auth import authenticated_admin, client_ip, current_admin, verify_csrf, verify_password
from admin.common import audit, flash, redirect, render
from core import lgpd
from core.audit import utcnow
from core.tenancy import ALL_ACCOUNTS
from database import get_db
from models import Account, AdminUser, ApiToken, OfferBot, OfferPost, Order, PromoOffer, User

router = APIRouter()


def save_signup(db: Session, admin: AdminUser, account: Account, *, name: str, phone: str, document: str,
                accept: bool, ip: str | None) -> list[str]:
    """Valida e grava o cadastro. Devolve a lista de erros (vazia = gravado, sem commit)."""
    errors = []
    if name.strip():
        account.name = name.strip()[:120]
    if phone.strip() or not account.phone:
        try:
            account.phone = lgpd.parse_phone(phone)
        except lgpd.InvalidData as exc:
            errors.append(str(exc))
    if document.strip() or not account.document_enc:
        try:
            lgpd.set_document(account, document)
        except lgpd.InvalidData as exc:
            errors.append(str(exc))
    if admin.terms_version != lgpd.terms_version():
        if not accept:
            errors.append("Para continuar, aceite os Termos de Uso e a Política de Privacidade.")
        else:
            admin.terms_version, admin.terms_accepted_at, admin.terms_ip = lgpd.terms_version(), utcnow(), ip
    return errors


@router.get("/welcome", response_class=HTMLResponse)
def welcome(request: Request, admin: AdminUser = Depends(authenticated_admin), db: Session = Depends(get_db)):
    account = db.get(Account, admin.account_id)
    missing = lgpd.missing(admin, account)
    if not missing:
        return redirect("/admin/")
    return render(request, "admin/welcome.html", admin, plain_layout=True, account=account, missing=missing, errors=[],
                  doc_masked=lgpd.masked_document(account), terms_version=lgpd.terms_version())


@router.post("/welcome")
def welcome_save(request: Request, name: str = Form("", max_length=120), phone: str = Form("", max_length=30),
                 document: str = Form("", max_length=30), accept: str = Form(""),
                 _csrf: None = Depends(verify_csrf), admin: AdminUser = Depends(authenticated_admin),
                 db: Session = Depends(get_db)):
    account = db.get(Account, admin.account_id, with_for_update=True)
    admin = db.get(AdminUser, admin.id, with_for_update=True, execution_options={ALL_ACCOUNTS: True})
    errors = save_signup(db, admin, account, name=name, phone=phone, document=document, accept=accept == "1",
                         ip=client_ip(request))
    if errors:
        db.rollback()
        account = db.get(Account, admin.account_id)
        return render(request, "admin/welcome.html", admin, plain_layout=True, account=account, missing=lgpd.missing(admin, account),
                      errors=errors, doc_masked=lgpd.masked_document(account), terms_version=lgpd.terms_version(),
                      form={"name": name, "phone": phone})
    audit(db, request, admin, "signup_completed", terms_version=admin.terms_version)
    db.commit()
    flash(request, "Cadastro completo. Bem-vindo!")
    return redirect("/admin/")


@router.post("/account/data")
def account_data_save(request: Request, name: str = Form("", max_length=120), phone: str = Form("", max_length=30),
                      document: str = Form("", max_length=30), _csrf: None = Depends(verify_csrf),
                      admin: AdminUser = Depends(current_admin), db: Session = Depends(get_db)):
    if not admin.is_superuser:
        flash(request, "Só o administrador principal da conta altera os dados de cadastro.", "error")
        return redirect("/admin/account#dados")
    account = db.get(Account, admin.account_id, with_for_update=True)
    errors = []
    if name.strip():
        account.name = name.strip()[:120]
    for raw, apply in ((phone, lambda v: setattr(account, "phone", lgpd.parse_phone(v))),
                       (document, lambda v: lgpd.set_document(account, v))):
        if raw.strip():
            try:
                apply(raw)
            except lgpd.InvalidData as exc:
                errors.append(str(exc))
    if errors:
        db.rollback()
        flash(request, " ".join(errors), "error")
        return redirect("/admin/account#dados")
    audit(db, request, admin, "account_data_updated", phone=bool(phone.strip()), document=bool(document.strip()))
    db.commit()
    flash(request, "Dados atualizados.")
    return redirect("/admin/account#dados")


def export_data(db: Session, admin: AdminUser) -> dict:
    """Tudo o que guardamos da conta (LGPD art. 18: acesso e portabilidade). Sem senhas nem tokens."""
    account = db.get(Account, admin.account_id)
    opts = {ALL_ACCOUNTS: True}
    acc_id = account.id
    admins = db.scalars(select(AdminUser).where(AdminUser.account_id == acc_id), execution_options=opts).all()
    bots = db.scalars(select(OfferBot).where(OfferBot.account_id == acc_id), execution_options=opts).all()
    count = lambda model: db.scalar(select(func.count()).select_from(model).where(model.account_id == acc_id)  # noqa: E731
                                    .execution_options(**opts)) or 0
    iso = lambda d: d.isoformat() if d else None  # noqa: E731
    return {
        "gerado_em": utcnow().isoformat(),
        "conta": {"id": acc_id, "nome": account.name, "email": account.email, "telefone": account.phone,
                  "documento_tipo": account.document_kind, "documento": lgpd.document_number(account) or None,
                  "plano": account.plan, "situacao": account.status.value, "criada_em": iso(account.created_at),
                  "pago_ate": iso(account.paid_until), "exclusao_pedida_em": iso(account.deletion_requested_at)},
        "acessos": [{"usuario": a.username, "email": a.email, "google": a.google_email, "criado_em": iso(a.created_at),
                     "ultimo_login": iso(a.last_login_at), "dois_fatores": a.totp_enabled,
                     "termos_versao": a.terms_version, "termos_aceitos_em": iso(a.terms_accepted_at),
                     "termos_ip": a.terms_ip} for a in admins],
        "bots_de_ofertas": [{"nome": b.name, "ligado": b.is_active, "telegram": b.telegram_username,
                             "criado_em": iso(b.created_at)} for b in bots],
        "totais": {"ofertas": count(PromoOffer), "posts": count(OfferPost), "clientes_do_bot_de_vendas": count(User),
                   "pedidos": count(Order), "aparelhos_do_app": count(ApiToken)},
    }


@router.get("/account/export")
def account_export(request: Request, admin: AdminUser = Depends(current_admin), db: Session = Depends(get_db)):
    data = export_data(db, admin)
    audit(db, request, admin, "account_data_exported")
    db.commit()
    return Response(json.dumps(data, ensure_ascii=False, indent=2), media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="meus-dados.json"'})


@router.post("/account/delete-request")
def account_delete_request(request: Request, password: str = Form(..., max_length=256),
                           _csrf: None = Depends(verify_csrf), admin: AdminUser = Depends(current_admin),
                           db: Session = Depends(get_db)):
    account = db.get(Account, admin.account_id, with_for_update=True)
    if account.is_platform:
        flash(request, "A conta principal da plataforma não pode ser excluída por aqui.", "error")
        return redirect("/admin/account#dados")
    if not admin.is_superuser or not verify_password(admin.password_hash, password):
        flash(request, "Senha incorreta (ou você não é o administrador principal da conta).", "error")
        return redirect("/admin/account#dados")
    if account.deletion_requested_at is None:
        account.deletion_requested_at = utcnow()
        audit(db, request, admin, "account_deletion_requested")
        db.commit()
    flash(request, "Pedido de exclusão registrado. A equipe confirma por e-mail em até 15 dias. Dados que a lei "
                   "obriga a guardar (como notas fiscais) ficam pelo prazo legal.", "warn")
    return redirect("/admin/account#dados")


@router.post("/account/delete-request/cancel")
def account_delete_cancel(request: Request, _csrf: None = Depends(verify_csrf),
                          admin: AdminUser = Depends(current_admin), db: Session = Depends(get_db)):
    account = db.get(Account, admin.account_id, with_for_update=True)
    if admin.is_superuser and account.deletion_requested_at:
        account.deletion_requested_at = None
        audit(db, request, admin, "account_deletion_cancelled")
        db.commit()
        flash(request, "Pedido de exclusão cancelado.")
    return redirect("/admin/account#dados")
