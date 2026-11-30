"""Run a dry run now; report history; the report itself (same content as the Markdown report) with filters."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..reporting import render_markdown
from . import audit
from .deps import current_user, flash, get_db
from .models import KIND_DRY_RUN, TRIGGER_MANUAL, Run, Store, User
from .runner import StoreBusy, StoreNotReady
from .store_pages import get_store
from .templating import render

router = APIRouter()

OUTCOMES = ("would_activate", "blocked", "flagged")
OUTCOME_ORDER = {"would_activate": 0, "flagged": 1, "blocked": 2}
PAGE_SIZE = 50


def get_run(db: Session, run_id: int) -> tuple[Run, Store]:
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(404, "No such report.")
    return run, db.get(Store, run.store_id)


def users_by_id(db: Session, ids: set[int | None]) -> dict[int, str]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return dict(db.execute(select(User.id, User.email).where(User.id.in_(ids))).all())


@router.post("/stores/{slug}/run")
def run_now(slug: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = get_store(db, slug)
    runner = request.app.state.runner
    try:
        run_id = runner.start(store.id, KIND_DRY_RUN, TRIGGER_MANUAL, user_id=user.id)
    except (StoreBusy, StoreNotReady) as e:
        flash(request, str(e), "error")
        return RedirectResponse(f"/stores/{slug}", status_code=303)
    audit.record(db, "dry_run_requested", user=user, store_id=store.id, run_id=run_id, request=request)
    db.commit()
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@router.get("/stores/{slug}/reports")
def reports(slug: str, request: Request, page: int = 1, user: User = Depends(current_user),
            db: Session = Depends(get_db)):
    store = get_store(db, slug)
    page = max(page, 1)
    total = db.scalar(select(func.count(Run.id)).where(Run.store_id == store.id))
    runs = db.scalars(select(Run).where(Run.store_id == store.id).order_by(Run.id.desc())
                      .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)).all()
    who = users_by_id(db, {r.requested_by_id for r in runs})
    return render(request, "reports.html", store=store, runs=runs, who=who, page=page,
                  has_more=total > page * PAGE_SIZE)


@router.get("/runs/{run_id}")
def report(run_id: int, request: Request, outcome: str = "", user: User = Depends(current_user),
           db: Session = Depends(get_db)):
    run, store = get_run(db, run_id)
    rep = run.report or {}
    products = rep.get("products", [])
    counts = {o: sum(1 for p in products if p.get("outcome") == o) for o in OUTCOMES}
    shown = [p for p in products if not outcome or p.get("outcome") == outcome] if outcome in ("", *OUTCOMES) else []
    shown.sort(key=lambda p: (OUTCOME_ORDER.get(p.get("outcome"), 3), p.get("title") or ""))
    shown_ids = {p["product_id"] for p in shown}
    overview = [row for p, row in zip(products, rep.get("overview", []), strict=False) if p["product_id"] in shown_ids]
    who = users_by_id(db, {run.requested_by_id, run.approved_by_id})
    source = db.get(Run, run.source_run_id) if run.source_run_id else None
    from .approve import approval_problem  # approve.py imports this module
    can_approve = approval_problem(db, request.app.state.runner, run, store) is None
    return render(request, "report.html", run=run, store=store, rep=rep, products=shown, overview=overview,
                  counts=counts, outcome=outcome, who=who, source=source, can_approve=can_approve)


def _download_name(run: Run, store: Store, ext: str) -> str:
    date = (run.report or {}).get("generated_at", "")[:10] or "report"
    suffix = "-apply" if (run.report or {}).get("mode") == "apply" else ""
    return f"{store.slug}-{date}{suffix}-run{run.id}.{ext}"


@router.get("/runs/{run_id}/report.md")
def report_md(run_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    run, store = get_run(db, run_id)
    if not run.report:
        raise HTTPException(404, "This run has no report.")
    return PlainTextResponse(render_markdown(run.report), media_type="text/markdown; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="{_download_name(run, store, "md")}"'})


@router.get("/runs/{run_id}/report.json")
def report_json(run_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    run, store = get_run(db, run_id)
    if not run.report:
        raise HTTPException(404, "This run has no report.")
    body = json.dumps(run.report, ensure_ascii=False, indent=2, default=str)
    return Response(body, media_type="application/json", headers={
        "Content-Disposition": f'attachment; filename="{_download_name(run, store, "json")}"'})
