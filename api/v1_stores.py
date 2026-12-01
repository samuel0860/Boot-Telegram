"""API v1 do app — stores. Contrato em docs/API.md. Segue as mesmas regras de api/v1.py (tenancy, erros {detail:{message,code}})."""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1", tags=["app"])
