"""The web app.

Run it with:   uvicorn --factory shopify_audit.web.app:create_app --proxy-headers
(or `python -m shopify_audit.web` locally). Settings come from env vars, see settings.py.
"""

from __future__ import annotations

import logging
import os
from concurrent.futures import Executor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import Engine
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import approve, audit_pages, auth, banned_words, pages, report_pages, settings_pages, shopify_oauth, store_pages, user_pages
from .crypto import Crypto
from .db import init_db, make_engine, make_session_factory
from .deps import LoginRequired, csrf_protect
from .logs import configure_app_logging, install_log_masking
from .runner import DetectorFactory, FixtureStores, GatewayFactory, JobRunner
from .scheduler import DailyScheduler
from .settings import Settings
from .templating import render

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
SESSION_COOKIE = "audit_session"
SESSION_MAX_AGE = 12 * 3600  # seconds; the signed cookie is refused after this

CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
       "form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp, hsts: bool = True):
        self.app = app
        self.hsts = hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        is_static = scope.get("path", "").startswith("/static/")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                h.setdefault("X-Content-Type-Options", "nosniff")
                h.setdefault("X-Frame-Options", "DENY")
                h.setdefault("Referrer-Policy", "same-origin")
                h.setdefault("Content-Security-Policy", CSP)
                if not is_static:
                    h.setdefault("Cache-Control", "no-store")  # pages hold store data
                if self.hsts:
                    h.setdefault("Strict-Transport-Security", "max-age=31536000")
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        if request.method == "GET":
            target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            request.session["next"] = target
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        titles = {403: "Not allowed", 404: "Not found", 405: "Not allowed"}
        return render(request, "error.html", status_code=exc.status_code,
                      title=titles.get(exc.status_code, "Something went wrong"),
                      message=exc.detail if isinstance(exc.detail, str) else "")


def create_app(settings: Settings | None = None, *, engine: Engine | None = None, oauth_client: Any = None,
               fixtures: FixtureStores | None = None, gateway_factory: GatewayFactory | None = None,
               detector_factory: DetectorFactory | None = None, executor: Executor | None = None,
               start_scheduler: bool = True, shopify_http: httpx.Client | None = None) -> FastAPI:
    """Build the app. Tests pass fakes for Google sign-in, the store gateway and the job executor, and
    start_scheduler=False (they fire the daily job themselves)."""
    install_log_masking()
    configure_app_logging()
    settings = settings or Settings.from_env()
    engine = engine or make_engine(settings.database_url)
    init_db(engine)
    db = make_session_factory(engine)
    crypto = Crypto(settings.encryption_keys)
    if fixtures is None and settings.fixtures_dir is not None:
        fixtures = FixtureStores(settings.fixtures_dir)
        log.warning("APP_FIXTURES_DIR is set: every store uses the in-memory fixture store; nothing reaches Shopify")
    runner = JobRunner(db, crypto, fixtures=fixtures, gateway_factory=gateway_factory,
                       detector_factory=detector_factory, executor=executor,
                       shopify_oauth=shopify_oauth.ShopifyOAuth(shopify_http))

    scheduler = DailyScheduler(runner, db)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_scheduler:
            scheduler.start()
        yield
        scheduler.shutdown()
        runner.shutdown()

    app = FastAPI(title="Listing audit", docs_url=None, redoc_url=None, openapi_url=None,
                  dependencies=[Depends(csrf_protect)], lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.db = db
    app.state.crypto = crypto
    app.state.runner = runner
    app.state.shopify_oauth = runner.shopify_oauth  # one client for connecting and renewing
    app.state.scheduler = scheduler
    app.state.oauth = oauth_client if oauth_client is not None else auth.google_client(settings)
    with db() as s:
        banned_words.seed_banned_words(s, settings.config_dir / "banned_words.txt")
    log.info("sign-in: any Google account with a verified @%s address", settings.allowed_email_domain)
    if os.environ.get("REQUIRE_GOOGLE_WORKSPACE"):
        log.warning("REQUIRE_GOOGLE_WORKSPACE is no longer used and is ignored; you can delete it from .env")
    interrupted = runner.recover()
    scheduler.sync()
    if interrupted:
        log.warning("%d job(s) were interrupted by the last shutdown and are marked so", interrupted)

    # the last middleware added runs first
    app.add_middleware(SessionMiddleware, secret_key=settings.session_secret, session_cookie=SESSION_COOKIE,
                       max_age=SESSION_MAX_AGE, same_site="lax", https_only=settings.session_https_only)
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.session_https_only)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    for module in (auth, pages, store_pages, banned_words, report_pages, approve, settings_pages, audit_pages, user_pages, shopify_oauth):
        app.include_router(module.router)
    _register_error_handlers(app)
    return app
