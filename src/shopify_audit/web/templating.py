"""Jinja2 templates (autoescaped) and the render() helper every page uses."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.responses import Response

from .deps import csrf_token, is_admin, pop_flashes

TEMPLATES_DIR = Path(__file__).parent / "templates"


def _localtime(value: datetime | None, tz: str = "UTC", fmt: str = "%Y-%m-%d %H:%M") -> str:
    if value is None:
        return ""
    try:
        return value.astimezone(ZoneInfo(tz)).strftime(fmt)
    except Exception:  # noqa: BLE001 - unknown zone: show UTC
        return value.strftime(fmt) + " UTC"


env = Environment(loader=FileSystemLoader(TEMPLATES_DIR), autoescape=select_autoescape(["html"]))
env.filters["localtime"] = _localtime
templates = Jinja2Templates(env=env)


def render(request: Request, name: str, status_code: int = 200, **context: object) -> Response:
    user = getattr(request.state, "user", None)
    settings = request.app.state.settings
    base: dict[str, object] = {
        "user": user,
        "is_admin": is_admin(request, user),
        "allowed_domain": settings.allowed_email_domain,
    }
    if "session" in request.scope:
        base["csrf_token"] = csrf_token(request)
        base["flashes"] = pop_flashes(request)
    base.update(context)
    return templates.TemplateResponse(request, name, base, status_code=status_code)
