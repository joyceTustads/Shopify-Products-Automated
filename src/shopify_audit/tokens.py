"""Token handling. Tokens come only from environment variables and are never printed."""

from __future__ import annotations

import logging
import numbers
import os
import re
from pathlib import Path

# Shopify Admin tokens (shpat_, shpca_, shppa_ ...) and Google API keys (AIza...).
_TOKEN_PATTERNS = [
    re.compile(r"shp[a-z]{2}_[A-Za-z0-9]{8,}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
]

_known: set[str] = set()
log = logging.getLogger(__name__)


class MissingSecretError(RuntimeError):
    pass


def read_secret(env_name: str) -> str:
    """Read a secret from the environment and remember it so it can be masked later."""
    value = os.environ.get(env_name, "").strip()
    if not value:
        raise MissingSecretError(
            f"Environment variable {env_name} is not set. "
            f"Set it in your shell before running (see README, 'Create a per-store token')."
        )
    _known.add(value)
    return value


def remember(secret: str) -> None:
    """Register a secret that did not come from an env var (e.g. one decrypted from the web app's
    database) so that mask() hides it too. Very short strings are ignored: masking them would mangle text."""
    if secret and len(secret) >= 6:
        _known.add(secret)


def load_env_file(path: str | Path = ".env") -> list[str]:
    """Load NAME=value lines from a local .env file (git-ignored) into the environment.

    Variables that are already set win. Returns the variable names loaded (never the values).
    """
    p = Path(path)
    if not p.is_file():
        return []
    loaded = []
    seen: set[str] = set()
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip().removeprefix("export ").strip()
        value = value.strip()
        if value[:1] in ('"', "'") and value.count(value[0]) >= 2:
            value = value[1:value.index(value[0], 1)]          # "quoted value"  # comment
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()  # value  # comment
        if name in seen:  # names only, never values
            log.warning("%s is set more than once in %s; only the first line is used", name, p)
        elif name and value and name in os.environ:
            log.warning("%s is already set in this terminal's environment; the value in %s is not used", name, p)
        seen.add(name)
        if name and value and name not in os.environ:
            os.environ[name] = value
            loaded.append(name)
    return loaded


def mask(text: object) -> str:
    """Replace every known secret, and anything shaped like a token, with a masked form."""
    s = str(text)
    for secret in sorted(_known, key=len, reverse=True):
        if secret and secret in s:
            s = s.replace(secret, _masked(secret))
    for pat in _TOKEN_PATTERNS:
        s = pat.sub(lambda m: _masked(m.group(0)), s)
    return s


def _masked(secret: str) -> str:
    return secret[:4] + "****" if len(secret) > 8 else "****"


# numbers.Number also covers Decimal and numpy scalars, which "%d" / "%.2f" accept but a string would break
_NUMERIC = (numbers.Number, type(None))


def _mask_arg(a: object) -> object:
    # numbers stay numbers so "%d" still works; everything else is rendered and masked
    return a if isinstance(a, _NUMERIC) else mask(a)


def mask_record(record: logging.LogRecord) -> None:
    """Mask a log record's message, arguments and traceback in place. The args keep their shape
    (uvicorn's access-log formatter unpacks them)."""
    if not isinstance(record.msg, _NUMERIC):
        record.msg = mask(record.msg)
    if isinstance(record.args, tuple):
        record.args = tuple(_mask_arg(a) for a in record.args)
    elif isinstance(record.args, dict):
        record.args = {k: _mask_arg(v) for k, v in record.args.items()}
    if record.exc_info and record.exc_info[1] is not None:
        # tracebacks are formatted later from exc_info; pre-render and mask them now
        record.exc_text = mask(logging.Formatter().formatException(record.exc_info))
        record.exc_info = None
    if record.stack_info:
        record.stack_info = mask(record.stack_info)


class MaskingFilter(logging.Filter):
    """Masks tokens in every log line, whatever module wrote it."""

    def filter(self, record: logging.LogRecord) -> bool:
        mask_record(record)
        return True
