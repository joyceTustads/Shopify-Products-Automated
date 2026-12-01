"""Connect a store with Shopify (OAuth authorization code grant, offline access).

Each client store has its own app in Trustads' Shopify Dev Dashboard (custom distribution for that store;
Shopify only allows custom apps on stores of one organization). The store's row keeps that app's Client ID
and encrypted Client secret; this module turns an approval in Shopify into an encrypted access token.
"""

from __future__ import annotations

# Admin API access the pipeline needs: products, sales channels (publications), URL redirects
SCOPES = ["read_products", "write_products", "read_publications", "write_publications",
          "read_online_store_navigation", "write_online_store_navigation"]
INSTALL_PATH = "/shopify/install"    # the app's "App URL" in the Dev Dashboard
CALLBACK_PATH = "/shopify/callback"  # the app's "Allowed redirection URL"


def missing_scopes(granted: str) -> list[str]:
    have = {s.strip() for s in granted.split(",") if s.strip()}
    # write_x implies read_x on Shopify
    have |= {"read_" + s[len("write_"):] for s in have if s.startswith("write_")}
    return [s for s in SCOPES if s not in have]
