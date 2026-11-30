"""Mask secrets in every log record the web app process creates, whatever library logs it."""

from __future__ import annotations

import logging

from ..tokens import mask, mask_record


def install_log_masking() -> None:
    """Wrap the log record factory once, so masking happens before any handler or formatter runs."""
    old = logging.getLogRecordFactory()
    if getattr(old, "_masks_secrets", False):
        return

    def factory(*args, **kwargs):  # noqa: ANN002, ANN003
        record = old(*args, **kwargs)
        try:
            mask_record(record)
        except Exception:  # noqa: BLE001 - logging must never crash the app
            record.msg, record.args = mask(record.msg), ()
        return record

    factory._masks_secrets = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)


def configure_app_logging() -> None:
    """Send the app's own INFO logs (scheduler, job results) to stderr, where Render shows them. Uvicorn only
    sets up its own loggers. Every record is masked by install_log_masking()."""
    logger = logging.getLogger("shopify_audit")
    if any(getattr(h, "_listing_audit", False) for h in logger.handlers):
        return
    handler = logging.StreamHandler()
    handler._listing_audit = True  # type: ignore[attr-defined]
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs every URL at INFO
