"""Approve and apply: only the store's latest dry-run report, at most 7 days old (as in the CLI), once,
with the store slug typed, and never past the daily activation limit."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..cli import MAX_REPORT_AGE
from . import audit
from .deps import current_user, flash, get_db
from .models import KIND_APPLY, KIND_DRY_RUN, STATUS_SUCCEEDED, TRIGGER_MANUAL, Run, Store, User, utcnow
from .report_pages import get_run
from .runner import JobRunner, StoreBusy, StoreNotReady
from .store_pages import latest_dry_run
from .templating import render

router = APIRouter()


def approval_problem(db: Session, runner: JobRunner, run: Run, store: Store) -> str | None:
    """None if this dry-run report can be approved now, otherwise why not."""
    if run.kind != KIND_DRY_RUN or run.status != STATUS_SUCCEEDED or not run.report:
        return "Only a finished dry-run report can be approved."
    if run.approved_by_id is not None:
        return "This report was already approved and applied."
    if db.scalar(select(Run.id).where(Run.source_run_id == run.id, Run.kind == KIND_APPLY).limit(1)) is not None:
        return "This report was already applied (automatic mode)."
    latest = latest_dry_run(db, store.id)
    if latest is None or latest.id != run.id:
        return "A newer dry-run report exists. Approve the latest one."
    generated = datetime.fromisoformat(run.report["generated_at"])
    if runner.clock() - generated > MAX_REPORT_AGE:
        return f"This report is more than {MAX_REPORT_AGE.days} days old. Run a new dry run and review it."
    if not store.enabled:
        return "The store is disabled."
    if not run.would_activate:
        return "No products in this report would be activated."
    if store.daily_activation_limit - runner.activations_today(db, store.id, store.timezone) <= 0:
        return (f"Today's activation limit ({store.daily_activation_limit}) is used up. "
                "Approve a new dry run tomorrow.")
    return None


@router.get("/runs/{run_id}/approve")
def approve_page(run_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    run, store = get_run(db, run_id)
    runner: JobRunner = request.app.state.runner
    used = runner.activations_today(db, store.id, store.timezone)
    products = sorted((p for p in (run.report or {}).get("products", []) if p.get("outcome") == "would_activate"),
                      key=lambda p: p["product_id"])
    return render(request, "approve.html", run=run, store=store, products=products, used=used,
                  remaining=max(store.daily_activation_limit - used, 0),
                  problem=approval_problem(db, runner, run, store))


@router.post("/runs/{run_id}/approve")
async def approve(run_id: int, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    run, store = get_run(db, run_id)
    runner: JobRunner = request.app.state.runner
    form = await request.form()
    problem = approval_problem(db, runner, run, store)
    if problem:
        raise HTTPException(409, problem)
    if str(form.get("confirm_slug") or "").strip() != store.slug:
        flash(request, f"Type the store slug '{store.slug}' to approve. Nothing was changed.", "error")
        return RedirectResponse(f"/runs/{run.id}/approve", status_code=303)

    # claim the approval atomically: two people clicking at once can't both apply this report
    claimed = db.execute(update(Run).where(Run.id == run.id, Run.approved_by_id.is_(None))
                         .values(approved_by_id=user.id, approved_at=utcnow())).rowcount == 1
    db.commit()
    if not claimed:
        raise HTTPException(409, "This report was already approved and applied.")
    try:
        apply_id = runner.start(store.id, KIND_APPLY, TRIGGER_MANUAL, user_id=user.id, source_run_id=run.id)
    except BaseException as e:
        # the apply never started: release the approval so the report can be approved again
        db.rollback()
        db.execute(update(Run).where(Run.id == run.id).values(approved_by_id=None, approved_at=None))
        db.commit()
        if not isinstance(e, (StoreBusy, StoreNotReady)):
            raise
        flash(request, f"{e} Nothing was changed.", "error")
        return RedirectResponse(f"/runs/{run.id}", status_code=303)
    audit.record(db, "apply_approved", user=user, store_id=store.id, run_id=apply_id,
                 details={"dry_run": run.id, "would_activate": run.would_activate,
                          "daily_limit": store.daily_activation_limit}, request=request)
    db.commit()
    return RedirectResponse(f"/runs/{apply_id}", status_code=303)


def store_activation_counts(db: Session, runner: JobRunner, stores: list[Store]) -> dict[int, int]:
    return {s.id: runner.activations_today(db, s.id, s.timezone) for s in stores}


def pending_approval(db: Session, runner: JobRunner, store: Store) -> Run | None:
    run = latest_dry_run(db, store.id)
    if run is not None and approval_problem(db, runner, run, store) is None:
        return run
    return None

