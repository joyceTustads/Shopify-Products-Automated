"""Dashboard and health check."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .deps import current_user, get_db
from .models import Store, User
from .templating import render

router = APIRouter()


@router.get("/healthz", include_in_schema=False)
def healthz(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return PlainTextResponse("ok")


@router.get("/")
def dashboard(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    stores = db.scalars(select(Store).order_by(Store.name)).all()
    return render(request, "dashboard.html", stores=stores)
