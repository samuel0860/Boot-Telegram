"""Criar conta (cadastro público) — começa no plano Grátis."""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from admin.auth import client_ip, complete_login, login_session, verify_csrf
from admin.common import flash, redirect, render
from core import google_auth, lgpd, plans, signup
from database import get_db

router = APIRouter()


def _pending_google(request: Request) -> google_auth.GoogleIdentity | None:
    data = request.session.get("google_signup") or {}
    if not data or data.get("exp", 0) < time.time():
        request.session.pop("google_signup", None)
        return None
    return google_auth.GoogleIdentity(sub=data["sub"], email=data["email"], name=data.get("name", ""))


def _page(request: Request, errors=None, form=None):
    return render(request, "admin/signup.html", None, errors=errors or [], form=form or {},
                  google=_pending_google(request), free=plans.PLANS["gratis"], terms_version=lgpd.terms_version())


@router.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request):
    if request.session.get("admin_id"):
        return redirect("/admin/")
    return _page(request)


@router.post("/signup")
def signup_submit(request: Request, name: str = Form("", max_length=120), email: str = Form("", max_length=255),
                  phone: str = Form("", max_length=30), document: str = Form("", max_length=30),
                  password: str = Form("", max_length=256), accept: str = Form(""),
                  _csrf: None = Depends(verify_csrf), db: Session = Depends(get_db)):
    google = _pending_google(request)
    ip = client_ip(request)
    try:
        admin = signup.create_account(db, name=name, email=email, phone=phone, document=document, password=password,
                                      accept_terms=accept == "1", ip=ip, google=google)
    except signup.SignupError as exc:
        db.rollback()
        return _page(request, exc.errors, {"name": name, "email": email, "phone": phone})
    complete_login(db, admin, ip)
    login_session(request, admin)
    flash(request, f"Conta criada! Você está no plano Grátis ({plans.PLANS['gratis'].daily_posts} posts por dia). "
                   "Siga o guia abaixo para colocar o seu primeiro bot no ar.")
    return redirect("/admin/ajuda")
