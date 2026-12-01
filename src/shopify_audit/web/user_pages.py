"""People who have signed in. Admins can block someone: they can't sign in again and their open session ends
on their next click. (Removing them from Google Workspace also stops new sign-ins.)"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit
from .deps import flash, get_db, require_admin
from .models import User
from .templating import render

router = APIRouter()


@router.get("/users")
def users_page(request: Request, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    users = db.scalars(select(User).order_by(User.blocked, User.email)).all()
    admins = request.app.state.settings.admin_emails
    return render(request, "users.html", users=users, admins=admins)


@router.post("/users/{user_id}/blocked")
async def set_blocked(user_id: int, request: Request, admin: User = Depends(require_admin),
                      db: Session = Depends(get_db)):
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(404, "No such user.")
    block = (await request.form()).get("blocked") == "1"
    if block and target.id == admin.id:
        raise HTTPException(400, "You can't block yourself.")
    if block and request.app.state.settings.is_admin(target.email):
        raise HTTPException(400, "Admins are set in ADMIN_EMAILS. Remove the address there first.")
    if target.blocked != block:
        target.blocked = block
        audit.record(db, "user_blocked" if block else "user_unblocked", user=admin,
                     details={"email": target.email}, request=request)
        db.commit()
    flash(request, f"{target.email} is {'blocked' if block else 'allowed again'}.", "ok")
    return RedirectResponse("/users", status_code=303)
