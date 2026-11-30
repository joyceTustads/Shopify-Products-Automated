"""The store gateway: every read and write the pipeline needs, behind one interface.

ShopifyGateway talks to the real Admin API (only when you run the CLI against a real store).
FakeGateway keeps a store in memory; tests and --fixtures demo runs use it, so nothing
touches the network.
"""

from __future__ import annotations

import copy
import json
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

import httpx

from ..models import Collection, Media, Product, Publication, Variant
from . import queries as q
from .client import ShopifyGraphQLClient


class StoreGateway(ABC):
    # reads
    @abstractmethod
    def archived_products(self) -> list[Product]: ...
    @abstractmethod
    def get_product(self, product_id: str) -> Product | None: ...
    @abstractmethod
    def collections(self) -> list[Collection]: ...
    @abstractmethod
    def publications(self) -> list[Publication]: ...
    @abstractmethod
    def product_id_for_handle(self, handle: str) -> str | None: ...
    @abstractmethod
    def redirect_target(self, path: str) -> str | None: ...
    @abstractmethod
    def fetch_image(self, url: str) -> bytes: ...

    # writes (each is sent once; callers re-read on failure)
    @abstractmethod
    def update_product(self, product_id: str, fields: dict[str, Any]) -> None: ...
    @abstractmethod
    def publish(self, product_id: str, publication_ids: list[str]) -> None: ...
    @abstractmethod
    def create_collection(self, title: str) -> Collection: ...
    @abstractmethod
    def add_to_collection(self, collection_id: str, product_id: str) -> None: ...
    @abstractmethod
    def set_variant_media(self, product_id: str, variant_media: dict[str, str]) -> None: ...
    @abstractmethod
    def create_redirect(self, path: str, target: str) -> None: ...


# ---------------------------------------------------------------------------------------------
# GraphQL node -> model
# ---------------------------------------------------------------------------------------------

def _nodes(obj: dict[str, Any] | None) -> list[dict[str, Any]]:
    return (obj or {}).get("nodes") or []


def product_from_node(n: dict[str, Any]) -> Product:
    media: list[Media] = []
    for i, m in enumerate(_nodes(n.get("media")), 1):
        img = m.get("image") or {}
        if m.get("mediaContentType", "IMAGE") != "IMAGE" or not img.get("url"):
            continue
        media.append(Media(id=m["id"], url=img["url"], alt=m.get("alt") or "",
                           width=img.get("width"), height=img.get("height"), position=i))
    variants = [
        Variant(
            id=v["id"], title=v.get("title") or "",
            options={o["name"]: o["value"] for o in v.get("selectedOptions") or []},
            sku=v.get("sku") or "", price=str(v.get("price") or ""),
            media_ids=[x["id"] for x in _nodes(v.get("media"))],
        )
        for v in _nodes(n.get("variants"))
    ]
    options = [(o["name"], [x["name"] for x in o.get("optionValues") or []]) for o in n.get("options") or []]
    seo = n.get("seo") or {}
    return Product(
        id=n["id"], title=n.get("title") or "", handle=n.get("handle") or "",
        description_html=n.get("descriptionHtml") or "", vendor=n.get("vendor") or "",
        product_type=n.get("productType") or "", tags=list(n.get("tags") or []),
        status=n.get("status") or "", options=options, variants=variants, media=media,
        collections=[Collection(c["id"], c["title"], c.get("handle") or "", bool(c.get("ruleSet")))
                     for c in _nodes(n.get("collections"))],
        publication_ids=[p["publication"]["id"] for p in _nodes(n.get("resourcePublications"))
                         if p.get("isPublished")],
        metafields={f"{m['namespace']}.{m['key']}": m.get("value") or "" for m in _nodes(n.get("metafields"))},
        seo_title=seo.get("title") or "", seo_description=seo.get("description") or "",
        published_at=n.get("publishedAt"),
    )


class ShopifyGateway(StoreGateway):
    def __init__(self, client: ShopifyGraphQLClient, image_http: httpx.Client | None = None):
        self.c = client
        self._img = image_http or httpx.Client(timeout=30, follow_redirects=True)
        self._collections: list[Collection] | None = None

    def archived_products(self) -> list[Product]:
        out: list[Product] = []
        cursor = None
        while True:
            data = self.c.read(q.ARCHIVED_PRODUCTS, {"cursor": cursor})["products"]
            out += [product_from_node(n) for n in data["nodes"]]
            if not data["pageInfo"]["hasNextPage"]:
                return out
            cursor = data["pageInfo"]["endCursor"]

    def get_product(self, product_id: str) -> Product | None:
        node = self.c.read(q.PRODUCT_BY_ID, {"id": product_id}).get("product")
        return product_from_node(node) if node else None

    def collections(self) -> list[Collection]:
        out: list[Collection] = []
        cursor = None
        while True:
            data = self.c.read(q.COLLECTIONS, {"cursor": cursor})["collections"]
            out += [Collection(n["id"], n["title"], n.get("handle") or "", bool(n.get("ruleSet")))
                    for n in data["nodes"]]
            if not data["pageInfo"]["hasNextPage"]:
                return out
            cursor = data["pageInfo"]["endCursor"]

    def publications(self) -> list[Publication]:
        return [Publication(n["id"], n.get("name") or "") for n in _nodes(self.c.read(q.PUBLICATIONS)["publications"])]

    def product_id_for_handle(self, handle: str) -> str | None:
        node = self.c.read(q.PRODUCT_ID_BY_HANDLE, {"handle": handle}).get("productByIdentifier")
        return node["id"] if node else None

    def redirect_target(self, path: str) -> str | None:
        nodes = _nodes(self.c.read(q.URL_REDIRECTS_BY_PATH, {"query": f"path:{path}"})["urlRedirects"])
        for n in nodes:
            if n["path"] == path:
                return n["target"]
        return None

    def fetch_image(self, url: str) -> bytes:
        delay = 1.0
        for attempt in range(3):
            try:
                r = self._img.get(url)
                r.raise_for_status()
                return r.content
            except httpx.HTTPError:
                if attempt == 2:
                    raise
                import time
                time.sleep(delay); delay *= 2
        raise RuntimeError("unreachable")

    def update_product(self, product_id: str, fields: dict[str, Any]) -> None:
        self.c.write(q.PRODUCT_UPDATE, {"product": {"id": product_id, **fields}}, "productUpdate")

    def publish(self, product_id: str, publication_ids: list[str]) -> None:
        self.c.write(q.PUBLISHABLE_PUBLISH,
                     {"id": product_id, "input": [{"publicationId": p} for p in publication_ids]},
                     "publishablePublish")

    def create_collection(self, title: str) -> Collection:
        res = self.c.write(q.COLLECTION_CREATE, {"input": {"title": title}}, "collectionCreate")
        c = res["collection"]
        return Collection(c["id"], c["title"], c.get("handle") or "", False)

    def add_to_collection(self, collection_id: str, product_id: str) -> None:
        self.c.write(q.COLLECTION_ADD_PRODUCTS, {"id": collection_id, "productIds": [product_id]},
                     "collectionAddProducts")

    def set_variant_media(self, product_id: str, variant_media: dict[str, str]) -> None:
        self.c.write(q.VARIANTS_BULK_UPDATE,
                     {"productId": product_id,
                      "variants": [{"id": v, "mediaId": m} for v, m in variant_media.items()]},
                     "productVariantsBulkUpdate")

    def create_redirect(self, path: str, target: str) -> None:
        self.c.write(q.URL_REDIRECT_CREATE, {"urlRedirect": {"path": path, "target": target}}, "urlRedirectCreate")


# ---------------------------------------------------------------------------------------------
# In-memory store for tests and demo runs
# ---------------------------------------------------------------------------------------------

class FakeGateway(StoreGateway):
    """A store held in memory. Records every write in `writes` so tests can assert on them.

    `fail_writes` makes the named write kinds raise WriteError (to test the re-read path);
    `fail_writes_after_applying` makes them apply AND raise (outcome unknown, like a timeout).
    """

    def __init__(self, products: list[Product], collections: list[Collection], publications: list[Publication],
                 other_handles: dict[str, str] | None = None, redirects: dict[str, str] | None = None,
                 images: dict[str, bytes] | None = None):
        self.products = {p.id: copy.deepcopy(p) for p in products}
        self._collections = list(collections)
        self.collection_members: dict[str, set[str]] = {c.id: set() for c in collections}
        for p in products:
            for c in p.collections:
                self.collection_members.setdefault(c.id, set()).add(p.id)
        self._publications = list(publications)
        self.other_handles = dict(other_handles or {})  # handle -> product id of non-archived products
        self.redirects = dict(redirects or {})
        self.images = dict(images or {})
        self.writes: list[tuple[str, Any]] = []
        self.fail_writes: set[str] = set()
        self.fail_writes_after_applying: set[str] = set()
        self._next_id = 1

    # reads
    def archived_products(self) -> list[Product]:
        return [self._view(p) for p in self.products.values() if p.status == "ARCHIVED"]

    def get_product(self, product_id: str) -> Product | None:
        p = self.products.get(product_id)
        return self._view(p) if p else None

    def _view(self, p: Product) -> Product:
        p = copy.deepcopy(p)
        p.collections = [c for c in self._collections if p.id in self.collection_members.get(c.id, set())]
        return p

    def collections(self) -> list[Collection]:
        return list(self._collections)

    def publications(self) -> list[Publication]:
        return list(self._publications)

    def product_id_for_handle(self, handle: str) -> str | None:
        for p in self.products.values():
            if p.handle == handle:
                return p.id
        return self.other_handles.get(handle)

    def redirect_target(self, path: str) -> str | None:
        return self.redirects.get(path)

    def fetch_image(self, url: str) -> bytes:
        if url not in self.images:
            raise FileNotFoundError(f"fixture image not found for {url}")
        return self.images[url]

    # writes
    def _write(self, kind: str, payload: Any, apply) -> Any:
        from .client import WriteError
        if kind in self.fail_writes:
            self.writes.append((kind + ":failed", payload))
            raise WriteError(f"simulated failure for {kind}")
        result = apply()
        self.writes.append((kind, payload))
        if kind in self.fail_writes_after_applying:
            raise WriteError(f"simulated timeout after {kind} was applied")
        return result

    def update_product(self, product_id: str, fields: dict[str, Any]) -> None:
        def go():
            p = self.products[product_id]
            for k, v in fields.items():
                setattr(p, {"productType": "product_type"}.get(k, k), v)
        self._write("update_product", {"id": product_id, **fields}, go)

    def publish(self, product_id: str, publication_ids: list[str]) -> None:
        def go():
            p = self.products[product_id]
            p.publication_ids = sorted(set(p.publication_ids) | set(publication_ids))
        self._write("publish", {"id": product_id, "publications": publication_ids}, go)

    def create_collection(self, title: str) -> Collection:
        def go():
            c = Collection(id=f"gid://shopify/Collection/new{self._next_id}", title=title,
                           handle=title.lower().replace(" ", "-"))
            self._next_id += 1
            self._collections.append(c)
            self.collection_members[c.id] = set()
            return c
        return self._write("create_collection", {"title": title}, go)

    def add_to_collection(self, collection_id: str, product_id: str) -> None:
        self._write("add_to_collection", {"collection": collection_id, "product": product_id},
                    lambda: self.collection_members.setdefault(collection_id, set()).add(product_id))

    def set_variant_media(self, product_id: str, variant_media: dict[str, str]) -> None:
        def go():
            for v in self.products[product_id].variants:
                if v.id in variant_media:
                    v.media_ids = [variant_media[v.id]]
        self._write("set_variant_media", {"product": product_id, "variants": variant_media}, go)

    def create_redirect(self, path: str, target: str) -> None:
        def go():
            self.redirects[path] = target
        self._write("create_redirect", {"path": path, "target": target}, go)

    # loading a fixture store from disk
    @classmethod
    def from_dir(cls, directory: str | Path) -> "FakeGateway":
        d = Path(directory)
        data = json.loads((d / "store.json").read_text(encoding="utf-8"))
        products = [product_from_node(n) for n in data["products"]]
        collections = [Collection(c["id"], c["title"], c.get("handle", ""), c.get("is_smart", False))
                       for c in data.get("collections", [])]
        pubs = [Publication(p["id"], p["name"]) for p in data.get("publications", [])]
        images = {}
        for url, fname in data.get("images", {}).items():
            images[url] = (d / "images" / fname).read_bytes()
        return cls(products, collections, pubs, data.get("other_handles"), data.get("redirects"), images)
