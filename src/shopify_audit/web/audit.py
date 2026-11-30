"""The audit log: who did what. Details are masked; never pass a secret in them."""

from __future__ import annotations

from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from ..tokens import mask
from .models import AuditLog, User


def _masked(value: Any) -> Any:
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, dict):
        return {str(k): _masked(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_masked(v) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return mask(str(value))


def client_ip(request: Request | None) -> str:
    if request is None or request.client is None:
        return ""
    return request.client.host[:64]


def record(db: Session, action: str, *, user: User | None = None, email: str = "", store_id: int | None = None,
           run_id: int | None = None, details: dict[str, Any] | None = None,
           request: Request | None = None) -> AuditLog:
    """Add an audit entry to the session (the caller commits). user=None means the scheduler or an anonymous visitor."""
    entry = AuditLog(user_id=user.id if user else None, email=(user.email if user else email)[:320], action=action,
                     store_id=store_id, run_id=run_id, details=_masked(details or {}), ip=client_ip(request))
    db.add(entry)
    return entry
