"""Shared fixtures. Every test runs with the network disabled."""

from __future__ import annotations

import io
import logging
import socket
import threading
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

from shopify_audit.checks.banned_words import BannedWordMatcher
from shopify_audit.checks.image_brand import StubBrandDetector
from shopify_audit.config import load_stores
from shopify_audit.context import AuditContext
from shopify_audit.models import Collection, Media, Product, Publication, Variant
from shopify_audit.shopify.gateway import FakeGateway

from tests.web_support import (client, fixture_stores, google, web_app, web_db,  # noqa: E402,F401  (web fixtures)
                               web_settings)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
DEMO = FIXTURES / "demo_store"


_REAL_CONNECT = socket.socket.connect
_REAL_SOCKETPAIR = socket.socketpair
_in_socketpair = threading.local()


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any attempt to open a socket fails the test: no Shopify, no Google, nothing external.

    One narrow exception: asyncio's event loop (used by the web app's TestClient) needs an in-process
    socket pair, and on Windows Python builds it by connecting to its own 127.0.0.1 listener. A connect
    is allowed only while socket.socketpair() runs, and only to loopback.
    """
    def guard(*args, **kwargs):
        raise RuntimeError("network access is disabled in tests")

    def guarded_connect(sock, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else None
        if getattr(_in_socketpair, "active", False) and host in ("127.0.0.1", "::1"):
            return _REAL_CONNECT(sock, address)
        raise RuntimeError("network access is disabled in tests")

    def local_socketpair(*args, **kwargs):
        _in_socketpair.active = True
        try:
            return _REAL_SOCKETPAIR(*args, **kwargs)
        finally:
            _in_socketpair.active = False

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guard)
    monkeypatch.setattr(socket, "create_connection", guard)
    monkeypatch.setattr(socket, "socketpair", local_socketpair)


@pytest.fixture(autouse=True)
def restore_logging():
    """The CLI's setup_logging() replaces the root handlers; put logging back after every test."""
    root = logging.getLogger()
    handlers, level, factory = root.handlers[:], root.level, logging.getLogRecordFactory()
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    logging.setLogRecordFactory(factory)


@pytest.fixture
def store():
    return load_stores(FIXTURES / "stores.json")[0]


@pytest.fixture
def matcher(store):
    return BannedWordMatcher.from_file(store.banned_words_file)


def make_image(kind: str = "sharp", size: tuple[int, int] = (1000, 1000), fmt: str = "PNG") -> bytes:
    w, h = size
    if kind == "blank":
        im = Image.new("RGB", size, (240, 240, 240))
    else:
        rng = np.random.default_rng(0)
        im = Image.new("RGB", size, (235, 235, 235))
        d = ImageDraw.Draw(im)
        for _ in range(60):
            x, y = int(rng.integers(0, w)), int(rng.integers(0, h))
            d.rectangle([x, y, x + int(rng.integers(10, max(11, w // 4))), y + int(rng.integers(10, max(11, h // 4)))],
                        fill=tuple(int(c) for c in rng.integers(0, 200, 3)))
        if kind == "blurry":
            from PIL import ImageFilter
            im = im.filter(ImageFilter.GaussianBlur(radius=max(w, h) / 25))
        elif kind == "soft":
            from PIL import ImageFilter
            im = im.filter(ImageFilter.GaussianBlur(radius=2.2))
    buf = io.BytesIO()
    im.save(buf, fmt)
    return buf.getvalue()


def make_product(**overrides) -> Product:
    """A product that passes every step on its own (in a store built by make_ctx)."""
    body = ("<p>Stilren jakke.</p><ul><li>Type: Jakke</li><li>Passform: Normal</li><li>Farge: Svart</li>"
            "<li>Materiale: 100% Polyester</li><li>Vaskeanvisning: Maskinvask</li><li>Pakkeinnhold: 1 Jakke</li></ul>")
    media = [Media("m1", "https://cdn.test/jakke_svart_1.png", "", 1000, 1000, 1)]
    variants = [Variant(f"v{i}", f"Svart / {s}", {"Farge": "Svart", "Størrelse": s}, f"SKU{i}", "499.00", ["m1"])
                for i, s in enumerate(["S", "M", "L"])]
    base = dict(
        id="p1", title="Vattert jakke med høy krage til kvinner", handle="vattert-jakke-med-hoy-krage-til-kvinner",
        description_html=body, vendor="Test Store", product_type="Jakke", tags=["Jakker til kvinner"],
        status="ARCHIVED", options=[("Farge", ["Svart"]), ("Størrelse", ["S", "M", "L"])], variants=variants,
        media=media, collections=[Collection("c1", "Jakker til kvinner")], publication_ids=["pub1", "pub2"],
    )
    base.update(overrides)
    return Product(**base)


@pytest.fixture
def make_ctx(store, matcher):
    def _make(products=None, collections=None, publications=None, images=None, brand=None, other_handles=None,
              redirects=None):
        products = products if products is not None else [make_product()]
        collections = collections if collections is not None else [Collection("c1", "Jakker til kvinner")]
        publications = publications if publications is not None else [
            Publication("pub1", "Online Store"), Publication("pub2", "Shop"), Publication("pos", "Point of Sale")]
        if images is None:
            images = {m.url: make_image("sharp") for p in products for m in p.media}
        if brand is None:
            brand = {url: {"verdict": "clean", "confidence": 0.97} for url in images}
        gw = FakeGateway(products, collections, publications, other_handles, redirects, images)
        return AuditContext(store=store, gateway=gw, matcher=matcher, brand_detector=StubBrandDetector(brand))
    return _make
