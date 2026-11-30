"""Meu plano: plano atual, uso do dia e os planos para assinar (vale no site e no app)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from admin.auth import current_admin
from admin.common import current_account, render
from core import plans
from core.audit import utcnow
from database import get_db
from models import AdminUser

router = APIRouter()


def plan_summary(db: Session, account) -> dict:
    plan = plans.spec(account.plan if account else None)
    return {"plan": plan, "quota": plans.quota(db, plan, utcnow(), account.id) if account else None,
            "plans": list(plans.PLANS.values()), "paid_until": account.paid_until if account else None}


@router.get("/billing", response_class=HTMLResponse)
def billing(request: Request, admin: AdminUser = Depends(current_admin), db: Session = Depends(get_db)):
    account = current_account(db)
    return render(request, "admin/billing.html", admin, **plan_summary(db, account), account=account)
