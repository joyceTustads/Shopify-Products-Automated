"""The audit log page: who did what, filterable by person, store and action."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .deps import current_user, get_db
from .models import AuditLog, Store, User
from .templating import render

router = APIRouter()
PAGE_SIZE = 100


@router.get("/audit-log")
def audit_log(request: Request, email: str = "", store: str = "", action: str = "", page: int = 1,
              user: User = Depends(current_user), db: Session = Depends(get_db)):
    page = max(page, 1)
    stores = db.scalars(select(Store).order_by(Store.name)).all()
    by_id = {s.id: s for s in stores}
    q = select(AuditLog)
    if email.strip():
        q = q.where(func.lower(AuditLog.email).contains(email.strip().lower()))
    selected = next((s for s in stores if s.slug == store), None)
    if selected is not None:
        q = q.where(AuditLog.store_id == selected.id)
    if action:
        q = q.where(AuditLog.action == action)
    total = db.scalar(select(func.count()).select_from(q.subquery()))
    entries = db.scalars(q.order_by(AuditLog.id.desc()).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)).all()
    actions = db.scalars(select(AuditLog.action).distinct().order_by(AuditLog.action)).all()
    rows = [{"e": e, "store": by_id.get(e.store_id),
             "details": json.dumps(e.details, ensure_ascii=False, default=str) if e.details else ""}
            for e in entries]
    return render(request, "audit_log.html", rows=rows, stores=stores, actions=actions, email=email, store=store,
                  action=action, page=page, has_more=total > page * PAGE_SIZE, total=total)
