"""Dashboard and health check."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .approve import pending_approval, store_activation_counts
from .deps import current_user, get_db
from .models import Store, User
from .store_pages import latest_dry_run
from .templating import render

router = APIRouter()


@router.get("/healthz", include_in_schema=False)
def healthz(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return PlainTextResponse("ok")


@router.get("/")
def dashboard(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    runner = request.app.state.runner
    stores = db.scalars(select(Store).order_by(Store.name)).all()
    rows = [{"store": s, "latest": latest_dry_run(db, s.id), "pending": pending_approval(db, runner, s)}
            for s in stores]
    return render(request, "dashboard.html", rows=rows, activated=store_activation_counts(db, runner, stores),
                  next_runs=request.app.state.scheduler.next_runs())
