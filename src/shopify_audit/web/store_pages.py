"""Add, edit, disable stores; edit their rules; switch mode (automatic: admins only)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit
from .crypto import last4
from .deps import current_user, flash, get_db, is_admin
from .models import KIND_DRY_RUN, MODE_APPROVE, MODE_AUTOMATIC, STATUS_SUCCEEDED, Run, Store, User
from .shopify_oauth import CALLBACK_PATH, INSTALL_PATH, SCOPES, missing_scopes
from .stores import (BRAND_TYPES, advanced_rules_json, changes, form_values, parse_rules_form, parse_store_form,
                     rule_templates, values_from_submitted)
from .templating import render

router = APIRouter()

EMPTY_PRODUCT_TYPE_ROWS = 3
EMPTY_GENDER_ROWS = 2


def _domain_taken(db: Session, form, store_id: int | None) -> bool:
    domain = str(form.get("shop_domain") or "").strip().lower().removeprefix("https://").rstrip("/")
    q = select(Store.id).where(Store.shop_domain == domain)
    if store_id is not None:
        q = q.where(Store.id != store_id)
    return db.scalar(q) is not None


def _disconnect(store: Store) -> None:
    store.token_encrypted = None
    store.token_last4 = ""
    store.token_source = ""
    store.refresh_token_encrypted = None
    store.token_expires_at = store.refresh_expires_at = store.connected_at = None
    store.granted_scopes = ""
    store.connected_by = ""


def _save_secrets(request: Request, store: Store, inp) -> dict[str, str]:  # noqa: ANN001
    """Encrypt a newly typed token or client secret. Returns audit details (never the values)."""
    crypto = request.app.state.crypto
    changed: dict[str, str] = {}
    if inp.token:
        replaced = store.token_encrypted is not None
        _disconnect(store)
        store.token_encrypted = crypto.encrypt(inp.token)
        store.token_last4 = last4(inp.token)
        store.token_source = "manual"
        changed["token"] = "replaced" if replaced else "saved"
    if inp.client_secret:
        replaced = store.client_secret_encrypted is not None
        store.client_secret_encrypted = crypto.encrypt(inp.client_secret)
        store.client_secret_last4 = last4(inp.client_secret)
        changed["client_secret"] = "replaced" if replaced else "saved"
    return changed


def _shopify_panel(request: Request, store: Store) -> dict[str, Any]:
    base = str(request.base_url).rstrip("/")
    return {"app_url": base + INSTALL_PATH, "redirect_url": base + CALLBACK_PATH, "scopes": ", ".join(SCOPES),
            "missing": missing_scopes(store.granted_scopes) if store.token_source == "shopify" else [],
            "demo": request.app.state.runner.fixtures is not None,
            "can_connect": bool(store.shopify_client_id and store.client_secret_encrypted)}


def get_store(db: Session, slug: str) -> Store:
    store = db.scalar(select(Store).where(Store.slug == slug))
    if store is None:
        raise HTTPException(404, f"No store '{slug}'.")
    return store


def _form_page(request: Request, *, store: Store | None, values: dict[str, Any], errors: list[str],
               status_code: int = 200, token_was_typed: bool = False):
    return render(request, "store_form.html", status_code=status_code, store=store, v=values, errors=errors,
                  templates=rule_templates(request.app.state.settings.config_dir), brand_types=BRAND_TYPES,
                  token_was_typed=token_was_typed)


@router.get("/stores/new")
def new_store(request: Request, user: User = Depends(current_user)):
    return _form_page(request, store=None, values=form_values(None), errors=[])


@router.post("/stores/new")
async def create_store(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    form = await request.form()
    slug = str(form.get("slug") or "").strip().lower()
    taken = db.scalar(select(Store.id).where(Store.slug == slug)) is not None
    inp = parse_store_form(form, existing=None, admin=is_admin(request, user), slug_taken=taken,
                           config_dir=request.app.state.settings.config_dir,
                           domain_taken=_domain_taken(db, form, None))
    if inp.errors:
        return _form_page(request, store=None, values=values_from_submitted(inp, None), errors=inp.errors,
                          status_code=400, token_was_typed=inp.token is not None)

    store = Store(**inp.values, mode=MODE_APPROVE, enabled=True, created_by_id=user.id, updated_by_id=user.id)
    _save_secrets(request, store, inp)
    db.add(store)
    db.flush()
    details = {f: inp.values[f] for f in ("name", "slug", "shop_domain", "vendor_name", "rules_template",
                                          "daily_activation_limit", "run_time", "timezone", "brand_detector")}
    details["token"] = "saved" if inp.token else "not set"
    details["shopify_client_id"] = inp.values["shopify_client_id"]
    details["client_secret"] = "saved" if inp.client_secret else "not set"
    audit.record(db, "store_created", user=user, store_id=store.id, details=details, request=request)
    db.commit()
    request.app.state.scheduler.sync()
    flash(request, f"Store '{store.name}' added. It runs in approve mode.", "ok")
    return RedirectResponse(f"/stores/{store.slug}", status_code=303)


def latest_dry_run(db: Session, store_id: int) -> Run | None:
    return db.scalar(select(Run).where(Run.store_id == store_id, Run.kind == KIND_DRY_RUN,
                                       Run.status == STATUS_SUCCEEDED).order_by(Run.id.desc()).limit(1))


@router.get("/stores/{slug}")
def store_page(slug: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = get_store(db, slug)
    from .approve import pending_approval  # approve.py imports this module
    runner = request.app.state.runner
    runs = db.scalars(select(Run).where(Run.store_id == store.id).order_by(Run.id.desc()).limit(8)).all()
    latest = latest_dry_run(db, store.id)
    ids = {r.requested_by_id for r in runs} | {latest.approved_by_id if latest else None}
    ids = {i for i in ids if i}
    who = dict(db.execute(select(User.id, User.email).where(User.id.in_(ids))).all()) if ids else {}
    return render(request, "store.html", store=store, runs=runs, who=who, latest=latest,
                  pending=pending_approval(db, runner, store),
                  activated_today=runner.activations_today(db, store.id, store.timezone),
                  next_run=request.app.state.scheduler.next_runs().get(store.id),
                  shopify=_shopify_panel(request, store))


@router.get("/stores/{slug}/edit")
def edit_store(slug: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = get_store(db, slug)
    return _form_page(request, store=store, values=form_values(store), errors=[])


@router.post("/stores/{slug}/edit")
async def update_store(slug: str, request: Request, user: User = Depends(current_user),
                       db: Session = Depends(get_db)):
    store = get_store(db, slug)
    form = await request.form()
    inp = parse_store_form(form, existing=store, admin=is_admin(request, user),
                           domain_taken=_domain_taken(db, form, store.id))
    if inp.errors:
        return _form_page(request, store=store, values=values_from_submitted(inp, store), errors=inp.errors,
                          status_code=400, token_was_typed=inp.token is not None)

    diff = changes(store, inp.values)
    if "shopify_client_id" in diff and store.token_source == "shopify":
        # a different Dev Dashboard app: the tokens of the old app are dropped; connect again
        _disconnect(store)
        diff["shopify_connection"] = "removed (the Shopify app changed); connect with Shopify again"
    for f, val in inp.values.items():
        setattr(store, f, val)
    diff.update(_save_secrets(request, store, inp))
    if diff:
        store.updated_by_id = user.id
        audit.record(db, "store_updated", user=user, store_id=store.id, details=diff, request=request)
        db.commit()
        request.app.state.scheduler.sync()
        flash(request, "Saved.", "ok")
    else:
        flash(request, "Nothing changed.")
    return RedirectResponse(f"/stores/{store.slug}", status_code=303)


@router.post("/stores/{slug}/enabled")
async def set_enabled(slug: str, request: Request, user: User = Depends(current_user),
                      db: Session = Depends(get_db)):
    store = get_store(db, slug)
    enable = (await request.form()).get("enabled") == "1"
    if store.enabled != enable:
        store.enabled = enable
        store.updated_by_id = user.id
        audit.record(db, "store_enabled" if enable else "store_disabled", user=user, store_id=store.id,
                     request=request)
        db.commit()
        request.app.state.scheduler.sync()
    flash(request, f"Store {'enabled' if enable else 'disabled: no scheduled runs, dry runs or applies'}.", "ok")
    return RedirectResponse(f"/stores/{store.slug}", status_code=303)


# ---------------------------------------------------------------------------------------------- mode

@router.get("/stores/{slug}/mode")
def mode_page(slug: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return render(request, "mode.html", store=get_store(db, slug))


@router.post("/stores/{slug}/mode")
async def set_mode(slug: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = get_store(db, slug)
    form = await request.form()
    new_mode = str(form.get("mode") or "")
    if new_mode not in (MODE_APPROVE, MODE_AUTOMATIC):
        raise HTTPException(400, "Unknown mode.")
    if new_mode == store.mode:
        return RedirectResponse(f"/stores/{store.slug}", status_code=303)
    if new_mode == MODE_AUTOMATIC:
        if not is_admin(request, user):
            audit.record(db, "mode_change_refused", user=user, store_id=store.id,
                         details={"to": new_mode, "reason": "not an admin"}, request=request)
            db.commit()
            raise HTTPException(403, "Only admins can switch a store to automatic mode.")
        if str(form.get("confirm_slug") or "").strip() != store.slug:
            return render(request, "mode.html", status_code=400, store=store,
                          errors=[f"Type the store slug '{store.slug}' to confirm."])
    audit.record(db, "mode_changed", user=user, store_id=store.id,
                 details={"from": store.mode, "to": new_mode}, request=request)
    store.mode = new_mode
    store.updated_by_id = user.id
    db.commit()
    if new_mode == MODE_AUTOMATIC:
        flash(request, f"Automatic mode is on. After each daily dry run, up to {store.daily_activation_limit} "
                       "would-activate products are changed and set ACTIVE without review.", "warn")
    else:
        flash(request, "Approve mode is on. Daily reports wait for someone to approve them.", "ok")
    return RedirectResponse(f"/stores/{store.slug}", status_code=303)


# --------------------------------------------------------------------------------------------- rules

def _rules_page(request: Request, store: Store, rules: dict[str, Any], errors: list[str], status_code: int = 200,
                advanced: str | None = None):
    pts = [{"name": n, **r} for n, r in (rules.get("product_types") or {}).items()]
    pts += [{"name": "", "clothing": False, "options": None, "collection": {"kind": "", "name": ""}}] \
        * EMPTY_PRODUCT_TYPE_ROWS
    genders = [{"name": n, "words": w} for n, w in (rules.get("gender_terms") or {}).items()]
    genders += [{"name": "", "words": []}] * EMPTY_GENDER_ROWS
    return render(request, "rules.html", status_code=status_code, store=store, rules=rules, product_types=pts,
                  genders=genders, advanced=advanced if advanced is not None else advanced_rules_json(rules),
                  errors=errors)


@router.get("/stores/{slug}/rules")
def rules_page(slug: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = get_store(db, slug)
    return _rules_page(request, store, store.rules or {}, [])


@router.post("/stores/{slug}/rules")
async def save_rules(slug: str, request: Request, user: User = Depends(current_user),
                     db: Session = Depends(get_db)):
    store = get_store(db, slug)
    form = await request.form()
    rules, errors = parse_rules_form(form)
    if errors:
        return _rules_page(request, store, rules, errors, status_code=400, advanced=str(form.get("advanced") or ""))
    old = store.rules or {}
    changed = sorted(k for k in set(old) | set(rules) if old.get(k) != rules.get(k))
    if changed:
        audit.record(db, "rules_updated", user=user, store_id=store.id,
                     details={k: {"from": old.get(k), "to": rules.get(k)} for k in changed}, request=request)
        store.rules = rules
        store.updated_by_id = user.id
        db.commit()
        flash(request, "Rules saved. They apply from the next dry run.", "ok")
    else:
        flash(request, "Nothing changed.")
    return RedirectResponse(f"/stores/{store.slug}", status_code=303)
