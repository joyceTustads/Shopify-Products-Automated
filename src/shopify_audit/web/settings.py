"""Web app settings. Everything comes from environment variables; secrets are never printed.

Required:  APP_ENCRYPTION_KEY, SESSION_SECRET, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, ALLOWED_EMAIL_DOMAIN
Optional:  DATABASE_URL        default sqlite:///data/app.db (use Postgres in production)
           ADMIN_EMAILS        comma-separated; only these may switch a store to automatic or change its daily limit
           REQUIRE_GOOGLE_WORKSPACE  default false; true = only Google Workspace accounts of the domain (hd claim)
           GOOGLE_VISION_API_KEY  used only when no Vision key is saved in the app
           SESSION_HTTPS_ONLY  default true; set false only for local http://localhost testing
           APP_FIXTURES_DIR    every store uses this in-memory fixture store instead of Shopify (offline demo)
           APP_CONFIG_DIR      default ./config: rules templates (rules/*.json) and the banned-words seed file
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .crypto import Crypto, CryptoError

REQUIRED = ["APP_ENCRYPTION_KEY", "SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "ALLOWED_EMAIL_DOMAIN"]
DEFAULT_DATABASE_URL = "sqlite:///data/app.db"
_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


class SettingsError(RuntimeError):
    pass


GOOGLE_ID_SUFFIX = ".apps.googleusercontent.com"


def _check_google_client(client_id: str, client_secret: str) -> None:
    """Catch the usual copy-paste mistakes before Google answers 'invalid_client'. Never shows the values."""
    if "replace" in client_id.lower():
        raise SettingsError("GOOGLE_CLIENT_ID is still the placeholder from .env.example: paste the Client ID of "
                            "your Google OAuth client (README, 'Create the Google sign-in (OAuth) client')")
    if client_secret.endswith(GOOGLE_ID_SUFFIX):
        raise SettingsError("GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET look swapped: the ID is the one ending in "
                            f"{GOOGLE_ID_SUFFIX}")
    if not client_id.endswith(GOOGLE_ID_SUFFIX) or any(c.isspace() for c in client_id):
        raise SettingsError(f"GOOGLE_CLIENT_ID should be one word ending in {GOOGLE_ID_SUFFIX} "
                            "(check for < >, spaces, or a cut-off copy)")
    if "replace" in client_secret.lower():
        raise SettingsError("GOOGLE_CLIENT_SECRET is still the placeholder from .env.example")


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    """true/false setting. Anything else stops the app, so a typo can't silently switch a check on or off."""
    value = (env.get(name) or "").strip().lower()
    if value == "":
        return default
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise SettingsError(f"{name} must be true or false (it is set to something else; check for a comment "
                        "or extra text after the value in .env)")


@dataclass(frozen=True)
class Settings:
    # repr=False: printing or logging a Settings object never shows a secret
    encryption_keys: str = field(repr=False)
    session_secret: str = field(repr=False)
    google_client_id: str = field(repr=False)
    google_client_secret: str = field(repr=False)
    allowed_email_domain: str
    database_url: str = field(default=DEFAULT_DATABASE_URL, repr=False)  # may hold a Postgres password
    admin_emails: frozenset[str] = frozenset()
    session_https_only: bool = True
    require_google_workspace: bool = False
    fixtures_dir: Path | None = None
    config_dir: Path = Path("config")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        missing = [n for n in REQUIRED if not (env.get(n) or "").strip()]
        if missing:
            raise SettingsError("missing environment variable(s): " + ", ".join(missing)
                                + " (see README, 'Deploy for the team')")
        _check_google_client(env["GOOGLE_CLIENT_ID"].strip(), env["GOOGLE_CLIENT_SECRET"].strip())
        domain = env["ALLOWED_EMAIL_DOMAIN"].strip().lower().lstrip("@")
        if not _DOMAIN_RE.match(domain):
            raise SettingsError("ALLOWED_EMAIL_DOMAIN must be a domain like trustads.digital")
        admins = frozenset(e.strip().lower() for e in (env.get("ADMIN_EMAILS") or "").split(",") if e.strip())
        outside = sorted(a for a in admins if not a.endswith("@" + domain))
        if outside:
            raise SettingsError(f"ADMIN_EMAILS has address(es) outside @{domain}: {', '.join(outside)}")
        try:
            Crypto(env["APP_ENCRYPTION_KEY"])
        except CryptoError as e:
            raise SettingsError(str(e)) from None
        fixtures = (env.get("APP_FIXTURES_DIR") or "").strip()
        return cls(
            encryption_keys=env["APP_ENCRYPTION_KEY"].strip(),
            session_secret=env["SESSION_SECRET"].strip(),
            google_client_id=env["GOOGLE_CLIENT_ID"].strip(),
            google_client_secret=env["GOOGLE_CLIENT_SECRET"].strip(),
            allowed_email_domain=domain,
            database_url=(env.get("DATABASE_URL") or "").strip() or DEFAULT_DATABASE_URL,
            admin_emails=admins,
            session_https_only=_flag(env, "SESSION_HTTPS_ONLY", True),
            require_google_workspace=_flag(env, "REQUIRE_GOOGLE_WORKSPACE", False),
            fixtures_dir=Path(fixtures) if fixtures else None,
            config_dir=Path((env.get("APP_CONFIG_DIR") or "").strip() or "config"),
        )

    def is_admin(self, email: str) -> bool:
        return email.strip().lower() in self.admin_emails
