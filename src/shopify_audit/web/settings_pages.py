"""App settings: the Google Vision API key (encrypted; GOOGLE_VISION_API_KEY is the fallback)."""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit
from .crypto import last4
from .deps import current_user, flash, get_db
from .models import Secret, User
from .runner import VISION_ENV, VISION_SECRET
from .templating import render

router = APIRouter()


def _vision(db: Session) -> Secret | None:
    return db.scalar(select(Secret).where(Secret.name == VISION_SECRET))


@router.get("/settings")
def settings_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return render(request, "settings.html", vision=_vision(db), env_key_set=bool(os.environ.get(VISION_ENV)),
                  env_name=VISION_ENV)


@router.post("/settings/vision-key")
async def save_vision_key(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    form = await request.form()
    key = str(form.get("key") or "").strip()
    if form.get("action") == "remove":
        secret = _vision(db)
        if secret is not None:
            db.delete(secret)
            audit.record(db, "vision_key_removed", user=user, request=request)
            db.commit()
            flash(request, "Google Vision key removed.", "ok")
        return RedirectResponse("/settings", status_code=303)
    if not key or any(c.isspace() for c in key) or not 20 <= len(key) <= 300:
        flash(request, "That doesn't look like an API key (no spaces, 20+ characters). Nothing was saved.", "error")
        return RedirectResponse("/settings", status_code=303)
    secret = _vision(db) or Secret(name=VISION_SECRET, value_encrypted="")
    replaced = secret.id is not None
    secret.value_encrypted = request.app.state.crypto.encrypt(key)
    secret.last4 = last4(key)
    secret.updated_by_id = user.id
    db.add(secret)
    audit.record(db, "vision_key_replaced" if replaced else "vision_key_saved", user=user, request=request)
    db.commit()
    flash(request, "Google Vision key saved.", "ok")
    return RedirectResponse("/settings", status_code=303)
