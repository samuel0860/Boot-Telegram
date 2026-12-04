"""Meu plano: plano atual, uso do dia, pagamento pela InfinitePay e aviso de plano vencido."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from admin.auth import current_admin, verify_csrf
from admin.common import current_account, flash, redirect, render
from core import infinitepay, plans
from core.audit import utcnow
from database import get_db
from models import AdminUser, PlanPayment

router = APIRouter()


def plan_summary(db: Session, account) -> dict:
    if plans.expire_if_overdue(account):
        db.commit()
    plan = plans.for_account(account)
    return {"plan": plan, "quota": plans.quota(db, plan, utcnow(), account.id) if account else None,
            "plans": list(plans.PLANS.values()), "paid_until": account.paid_until if account else None}


@router.get("/billing", response_class=HTMLResponse)
def billing(request: Request, admin: AdminUser = Depends(current_admin), db: Session = Depends(get_db)):
    account = current_account(db)
    summary = plan_summary(db, account)
    payments = db.scalars(select(PlanPayment).where(PlanPayment.account_id == account.id, PlanPayment.status != "pending")
                          .order_by(PlanPayment.id.desc()).limit(8)).all()
    return render(request, "admin/billing.html", admin, **summary, account=account, payments=payments,
                  infinitepay=infinitepay.enabled(), period_days=infinitepay.settings.plan_period_days)


@router.post("/billing/checkout")
def billing_checkout(request: Request, plan: str = Form(..., max_length=32), _csrf: None = Depends(verify_csrf),
                     admin: AdminUser = Depends(current_admin), db: Session = Depends(get_db)):
    account = current_account(db)
    spec = plans.PLANS.get(plan)
    if spec is None or spec.is_free or account.is_platform:
        flash(request, "Escolha um plano pago.", "error")
        return redirect("/admin/billing")
    try:
        payment = infinitepay.create_checkout(db, account, spec)
    except infinitepay.CheckoutError as exc:
        flash(request, str(exc), "error")
        return redirect("/admin/billing")
    db.commit()
    return redirect(payment.checkout_url)


@router.get("/billing/retorno")
def billing_return(request: Request, order_nsu: str = "", slug: str = "", transaction_nsu: str = "",
                   capture_method: str = "", receipt_url: str = "", admin: AdminUser = Depends(current_admin),
                   db: Session = Depends(get_db)):
    """Para onde a InfinitePay manda o cliente depois de pagar. O plano é liberado aqui ou pelo aviso (o que vier primeiro)."""
    account = current_account(db)
    payment = db.scalar(select(PlanPayment).where(PlanPayment.order_nsu == order_nsu[:64],
                                                  PlanPayment.account_id == account.id)) if order_nsu else None
    if payment is None:
        flash(request, "Não encontramos esse pagamento na sua conta.", "error")
        return redirect("/admin/billing")
    try:
        result, _ = infinitepay.confirm(db, payment.order_nsu, transaction_nsu[:80], slug[:80],
                                        capture_method=capture_method, receipt_url=receipt_url)
        db.commit()
    except Exception:   # noqa: BLE001 - o aviso (webhook) ainda confirma depois
        db.rollback()
        result = "waiting"
    if result.startswith("plan_") or result == "already_paid":
        db.refresh(account)
        flash(request, f"Pagamento confirmado! Seu plano {plans.spec(account.plan).name} está ativo até "
                       f"{account.paid_until.astimezone().strftime('%d/%m/%Y')}. Seus bots já estão liberados: "
                       "crie o seu bot e comece a lançar as promoções.")
        return redirect("/admin/")
    flash(request, "Estamos confirmando o seu pagamento. Pode levar alguns minutos: o plano é liberado sozinho "
                   "e você não precisa pagar de novo.", "warn")
    return redirect("/admin/billing")


@router.post("/billing/aviso-ok")
def billing_notice_ok(_csrf: None = Depends(verify_csrf), admin: AdminUser = Depends(current_admin),
                      db: Session = Depends(get_db)):
    account = current_account(db)
    account.plan_expired_from = account.plan_expired_at = None
    db.commit()
    return redirect("/admin/billing")
