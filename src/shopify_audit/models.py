"""Plain data objects shared by every module."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


class Status(StrEnum):
    PASS = "pass"    # step is fine (it may still propose fixes, e.g. set vendor)
    FLAG = "flag"    # needs human review; blocks activation
    BLOCK = "block"  # breaks a rule (banned word, branded image, missing content); blocks activation


@dataclass
class Media:
    id: str
    url: str
    alt: str = ""
    width: int | None = None
    height: int | None = None
    position: int = 0


@dataclass
class Variant:
    id: str
    title: str
    options: dict[str, str]
    sku: str = ""
    price: str = ""
    media_ids: list[str] = field(default_factory=list)


@dataclass
class Collection:
    id: str
    title: str
    handle: str = ""
    is_smart: bool = False


@dataclass
class Publication:
    id: str
    name: str


@dataclass
class Product:
    id: str
    title: str
    handle: str
    description_html: str
    vendor: str
    product_type: str
    tags: list[str]
    status: str
    options: list[tuple[str, list[str]]]
    variants: list[Variant]
    media: list[Media]
    collections: list[Collection] = field(default_factory=list)
    publication_ids: list[str] = field(default_factory=list)
    metafields: dict[str, str] = field(default_factory=dict)
    seo_title: str = ""
    seo_description: str = ""
    published_at: str | None = None

    def media_by_id(self) -> dict[str, Media]:
        return {m.id: m for m in self.media}


@dataclass
class Flag:
    step: str
    severity: Status  # FLAG or BLOCK
    reason: str
    confidence: float | None = None
    subject: str = ""  # e.g. a variant title, an image URL or a field name


@dataclass
class Change:
    """A write the tool would make. `kind` maps to one gateway write in apply.py."""

    step: str
    kind: str
    description: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class StepResult:
    step: str
    status: Status
    notes: list[str] = field(default_factory=list)
    flags: list[Flag] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_flags(cls, step: str, flags: list[Flag], **kw: Any) -> "StepResult":
        if any(f.severity == Status.BLOCK for f in flags):
            status = Status.BLOCK
        elif flags:
            status = Status.FLAG
        else:
            status = Status.PASS
        return cls(step=step, status=status, flags=flags, **kw)


@dataclass
class ProductAudit:
    product_id: str
    title: str
    handle: str
    steps: list[StepResult] = field(default_factory=list)

    @property
    def flags(self) -> list[Flag]:
        return [f for s in self.steps for f in s.flags]

    @property
    def changes(self) -> list[Change]:
        return [c for s in self.steps for c in s.changes]

    @property
    def outcome(self) -> str:
        """would_activate, blocked or flagged. These three partition the audited products."""
        statuses = {s.status for s in self.steps}
        if Status.BLOCK in statuses:
            return "blocked"
        if Status.FLAG in statuses:
            return "flagged"
        return "would_activate"

    def to_dict(self) -> dict[str, Any]:
        return {
            "product_id": self.product_id,
            "title": self.title,
            "handle": self.handle,
            "outcome": self.outcome,
            "steps": [_step_dict(s) for s in self.steps],
        }


def _step_dict(s: StepResult) -> dict[str, Any]:
    d = asdict(s)
    d["status"] = str(s.status)
    for f in d["flags"]:
        f["severity"] = str(f["severity"])
    return d
