"""Everything a step needs about the store, loaded once per run."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property

from .checks.banned_words import BannedWordMatcher
from .checks.image_brand import BrandDetector
from .config import StoreConfig
from .models import Collection, Publication
from .shopify.gateway import StoreGateway


@dataclass
class AuditContext:
    store: StoreConfig
    gateway: StoreGateway
    matcher: BannedWordMatcher
    brand_detector: BrandDetector
    # handle -> product id, for handles this run already plans to give to a product
    claimed_handles: dict[str, str] = field(default_factory=dict)

    @property
    def rules(self):
        return self.store.rules

    @cached_property
    def collections(self) -> list[Collection]:
        return self.gateway.collections()

    @cached_property
    def publications(self) -> list[Publication]:
        return self.gateway.publications()

    @cached_property
    def online_publications(self) -> list[Publication]:
        excluded = {n.lower() for n in self.rules.channels_exclude}
        return [p for p in self.publications if p.name.lower() not in excluded]
