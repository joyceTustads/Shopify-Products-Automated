"""Rebuilds tests/fixtures/demo_store (store.json + images). Offline; run:  python tests/fixtures/build_demo_store.py"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).parent / "demo_store"
CDN = "https://cdn.example.test/files/"


def sharp_image(seed: int, size: int = 900) -> np.ndarray:
    rng = np.random.default_rng(seed)
    img = np.full((size, size, 3), 235, np.uint8)
    for _ in range(40):  # garment-like shapes with hard edges
        x, y = rng.integers(0, size, 2)
        w, h = rng.integers(40, size // 3, 2)
        color = tuple(int(c) for c in rng.integers(0, 200, 3))
        cv2.rectangle(img, (int(x), int(y)), (int(x + w), int(y + h)), color, -1)
    noise = rng.integers(0, 12, (size, size, 1), dtype=np.uint8)
    return cv2.add(img, np.repeat(noise, 3, axis=2))


def write_images() -> dict[str, str]:
    files = {
        "bomber_svart_1.jpg": sharp_image(1),
        "bomber_svart_2.jpg": sharp_image(2),
        "chinos_beige_1.jpg": sharp_image(3),
        "logo_jacket_1.jpg": sharp_image(4),
        "unclear_coat_1.jpg": sharp_image(5),
        "blurry_pants_1.jpg": cv2.GaussianBlur(sharp_image(6), (0, 0), 25),
        "parkas_1.jpg": sharp_image(7),
        "jeans_1.jpg": sharp_image(8),
        "multi_1.jpg": sharp_image(9),
        "multi_2.jpg": sharp_image(10),
        "lamp_1.jpg": sharp_image(11),
    }
    for name, arr in files.items():
        cv2.imwrite(str(HERE / "images" / name), arr, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return {CDN + name: name for name in files}


BODY = ("<p>Stilren {what}.</p>\n<ul>\n<li>Type: {type}</li>\n<li>Passform: Normal passform</li>\n"
        "<li>Farge: {color}</li>\n<li>Materiale: 85% Polyester, 15% Bomull</li>\n"
        "<li>Vaskeanvisning: Maskinvask kaldt</li>\n<li>Pakkeinnhold: 1 {type}</li>\n</ul>")
SIZES = ["S", "M", "L", "XL", "2XL"]


def product(n: int, title: str, handle: str, ptype: str, tags: list[str], images: list[str], colors: list[str],
            body: str | None = None, vendor: str = "Example Store", published_at: str | None = None,
            pubs: list[str] | None = None, collections: list[dict] | None = None,
            variant_image: dict[str, str] | None = None, options: list[str] | None = None) -> dict:
    media = [{"id": f"gid://shopify/MediaImage/{n}{i}", "alt": "", "mediaContentType": "IMAGE",
              "image": {"url": CDN + img, "width": 900, "height": 900}} for i, img in enumerate(images, 1)]
    options = options if options is not None else ["Farge", "Størrelse"]
    variants = []
    for ci, color in enumerate(colors):
        for si, size in enumerate(SIZES if "Størrelse" in options else [""]):
            vid = f"gid://shopify/ProductVariant/{n}{ci}{si}"
            sel = [{"name": "Farge", "value": color}] + ([{"name": "Størrelse", "value": size}] if size else [])
            mid = (variant_image or {}).get(color)
            variants.append({"id": vid, "title": " / ".join(x for x in (color, size) if x), "sku": f"SKU-{n}-{ci}{si}",
                             "price": "499.00", "selectedOptions": sel,
                             "media": {"nodes": [{"id": mid}] if mid else []}})
    opts = [{"name": "Farge", "optionValues": [{"name": c} for c in colors]}]
    if "Størrelse" in options:
        opts.append({"name": "Størrelse", "optionValues": [{"name": s} for s in SIZES]})
    return {
        "id": f"gid://shopify/Product/{n}", "title": title, "handle": handle,
        "descriptionHtml": body or BODY.format(what=title.lower(), type=ptype, color=" / ".join(colors)),
        "vendor": vendor, "productType": ptype, "tags": tags, "status": "ARCHIVED", "publishedAt": published_at,
        "seo": {"title": None, "description": None}, "options": opts, "metafields": {"nodes": []},
        "collections": {"nodes": collections or []},
        "resourcePublications": {"nodes": [{"isPublished": True, "publication": {"id": p}} for p in pubs or []]},
        "media": {"nodes": media}, "variants": {"nodes": variants},
    }


def main() -> None:
    HERE.mkdir(parents=True, exist_ok=True)
    (HERE / "images").mkdir(exist_ok=True)
    images = write_images()
    ONLINE, SHOP, POS, GOOGLE = (f"gid://shopify/Publication/{i}" for i in (1, 2, 3, 4))
    jm = {"id": "gid://shopify/Collection/1", "title": "Jakker til menn", "handle": "jakker-til-menn"}
    products = [
        # 1. passes, but needs vendor, handle (+redirect), collection, channel and variant-image fixes
        product(1, "Bomberjakke med ribbestrikket krage til menn", "bomber-jacket-123", "Jakke", ["Jakker til menn"],
                ["bomber_svart_1.jpg", "bomber_svart_2.jpg"], ["Svart"], vendor="Supplier Ltd",
                published_at="2026-01-10T10:00:00Z", pubs=[ONLINE]),
        # 2. banned words (with tricks) -> blocked
        product(2, "Klassiske chinos med rett snitt til menn", "klassiske-chinos-med-rett-snitt-til-menn", "Bukse",
                ["Bukser til menn"], ["chinos_beige_1.jpg"], ["Beige"],
                body=BODY.format(what="chinos i pr3mium kvalitet, sup3r k0mfortabel", type="Bukse", color="Beige")),
        # 3. branded image -> blocked
        product(3, "Denimjakke med brystlommer til kvinner", "denimjakke-med-brystlommer-til-kvinner", "Jakke",
                ["Jakker til kvinner"], ["logo_jacket_1.jpg"], ["Blå"]),
        # 4. brand UNCLEAR -> flagged for review
        product(4, "Kort trenchcoat med belte til kvinner", "kort-trenchcoat-med-belte-til-kvinner", "Jakke",
                ["Jakker til kvinner"], ["unclear_coat_1.jpg"], ["Beige"]),
        # 5. very blurry image -> blocked
        product(5, "Joggebukser med snøring i livet til menn", "joggebukser-med-snoring-i-livet-til-menn", "Bukse",
                ["Bukser til menn"], ["blurry_pants_1.jpg"], ["Grå"]),
        # 6. collection "Bukser til kvinner" missing, near-duplicate "Bukse til kvinner" exists -> flagged
        product(6, "Vide dressbukser med høyt liv til kvinner", "vide-dressbukser-med-hoyt-liv-til-kvinner", "Bukse",
                ["Bukser til kvinner"], ["jeans_1.jpg"], ["Svart"]),
        # 7. wanted handle already used by an active product -> flagged
        product(7, "Oljebehandlet parkas med hette til kvinner", "parkas-old", "Jakke", ["Jakker til kvinner"],
                ["parkas_1.jpg"], ["Grønn"]),
        # 8. two colours, images don't name the colours -> variants flagged
        product(8, "Overshirt i bomullsblanding til menn", "overshirt-i-bomullsblanding-til-menn", "Jakke",
                ["Jakker til menn"], ["multi_1.jpg", "multi_2.jpg"], ["Rød", "Blå"]),
        # 9. non-clothing; its collection doesn't exist yet -> would create it and activate
        product(9, "Bordlampe i messing", "bordlampe-i-messing", "Home Accessories", ["Home Accessories"],
                ["lamp_1.jpg"], ["Gull"], options=["Farge"],
                body=BODY.format(what="bordlampe i messing", type="Lampe", color="Gull")),
    ]
    store = {
        "_comment": "In-memory demo store for `shopify-audit audit --fixtures tests/fixtures/demo_store`. "
                    "Rebuild with tests/fixtures/build_demo_store.py.",
        "products": products,
        "collections": [jm,
                        {"id": "gid://shopify/Collection/2", "title": "Jakker til kvinner", "handle": "jakker-til-kvinner"},
                        {"id": "gid://shopify/Collection/3", "title": "Bukser til menn", "handle": "bukser-til-menn"},
                        {"id": "gid://shopify/Collection/4", "title": "Bukse til kvinner", "handle": "bukse-til-kvinner"}],
        "publications": [{"id": ONLINE, "name": "Online Store"}, {"id": SHOP, "name": "Shop"},
                         {"id": POS, "name": "Point of Sale"}, {"id": GOOGLE, "name": "Google & YouTube"}],
        "other_handles": {"oljebehandlet-parkas-med-hette-til-kvinner": "gid://shopify/Product/999"},
        "redirects": {},
        "images": images,
        "brand_results": {
            **{CDN + n: {"verdict": "clean", "confidence": 0.95, "reasons": ["fixture: no logo found"]}
               for n in images.values() if not n.startswith(("logo_", "unclear_"))},
            CDN + "logo_jacket_1.jpg": {"verdict": "branded", "confidence": 0.91,
                                        "reasons": ["fixture: logo detected: Levi's (score 0.91)"]},
        },
    }
    (HERE / "store.json").write_text(json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"wrote {HERE}")


if __name__ == "__main__":
    main()
