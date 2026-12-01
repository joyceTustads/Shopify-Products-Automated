"""Minimal Shopify Admin GraphQL client on httpx.

- Reads retry with exponential backoff on network errors, HTTP 429/5xx and GraphQL THROTTLED.
- The client also pauses proactively when the query-cost bucket is nearly empty.
- Writes are sent once and never retried here. On any failure a WriteError is raised and the
  caller must re-read the record to find out whether the write happened.
- The token is sent only in the X-Shopify-Access-Token header and never appears in errors or logs.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import httpx

from ..tokens import mask

log = logging.getLogger(__name__)

RETRY_STATUS = {429, 500, 502, 503, 504}


class ShopifyError(RuntimeError):
    def __init__(self, message: str):
        super().__init__(mask(message))


class ReadError(ShopifyError):
    pass


class WriteError(ShopifyError):
    """A write failed or its outcome is unknown. Re-read before doing anything else."""


class ShopifyGraphQLClient:
    def __init__(
        self,
        shop_domain: str,
        token: str | Callable[[], str],
        api_version: str,
        *,
        transport: httpx.BaseTransport | None = None,
        max_read_attempts: int = 5,
        base_delay: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = 30.0,
    ):
        self.endpoint = f"https://{shop_domain}/admin/api/{api_version}/graphql.json"
        # a fixed token (CLI), or a function giving the current one (web app: expiring tokens are renewed)
        self._token_provider = token if callable(token) else None
        headers = {"Content-Type": "application/json"}
        if not callable(token):
            headers["X-Shopify-Access-Token"] = token
        self._http = httpx.Client(transport=transport, timeout=timeout, headers=headers)
        self.max_read_attempts = max_read_attempts
        self.base_delay = base_delay
        self._sleep = sleep

    def close(self) -> None:
        self._http.close()

    def _auth(self) -> dict[str, str]:
        return {"X-Shopify-Access-Token": self._token_provider()} if self._token_provider else {}

    # -- public -----------------------------------------------------------------------------

    def read(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        delay = self.base_delay
        last: str = ""
        for attempt in range(1, self.max_read_attempts + 1):
            try:
                resp = self._http.post(self.endpoint, json={"query": query, "variables": variables or {}},
                                       headers=self._auth())
            except httpx.TransportError as e:
                last = f"network error: {type(e).__name__}"
            else:
                if resp.status_code in RETRY_STATUS:
                    last = f"HTTP {resp.status_code}"
                    retry_after = resp.headers.get("Retry-After")
                    if retry_after:
                        try:
                            delay = max(delay, float(retry_after))
                        except ValueError:
                            pass
                elif resp.status_code >= 400:
                    raise ReadError(f"Shopify read failed: HTTP {resp.status_code} {resp.text[:300]}")
                else:
                    payload = resp.json()
                    if _is_throttled(payload):
                        last = "THROTTLED"
                        delay = max(delay, _throttle_wait(payload))
                    elif payload.get("errors"):
                        raise ReadError(f"Shopify GraphQL errors: {payload['errors']}")
                    else:
                        self._respect_cost(payload)
                        return payload["data"]
            if attempt < self.max_read_attempts:
                log.info("read attempt %d failed (%s); pausing %.1fs", attempt, last, delay)
                self._sleep(delay)
                delay = min(delay * 2, 60)
        raise ReadError(f"Shopify read failed after {self.max_read_attempts} attempts: {last}")

    def write(self, mutation: str, variables: dict[str, Any], result_key: str) -> dict[str, Any]:
        """Send a mutation exactly once. Raises WriteError on any failure or userErrors."""
        try:
            auth = self._auth()
        except Exception as e:  # noqa: BLE001 - no token: the write is not sent at all
            raise WriteError(f"write not sent: no access token ({mask(e)})") from None
        try:
            resp = self._http.post(self.endpoint, json={"query": mutation, "variables": variables}, headers=auth)
        except httpx.TransportError as e:
            raise WriteError(f"write outcome unknown (network error: {type(e).__name__}); re-read before retrying") from None
        if resp.status_code >= 400:
            raise WriteError(f"write failed or outcome unknown: HTTP {resp.status_code}")
        payload = resp.json()
        if _is_throttled(payload):
            self._sleep(_throttle_wait(payload))  # pause before the caller does its confirming read
            raise WriteError("write rejected: THROTTLED (not applied); re-read before retrying")
        if payload.get("errors"):
            raise WriteError(f"write failed: {payload['errors']}")
        result = (payload.get("data") or {}).get(result_key) or {}
        user_errors = result.get("userErrors") or []
        if user_errors:
            raise WriteError(f"write rejected by Shopify: {user_errors}")
        self._respect_cost(payload)
        return result

    # -- internals --------------------------------------------------------------------------

    def _respect_cost(self, payload: dict[str, Any]) -> None:
        cost = (payload.get("extensions") or {}).get("cost") or {}
        status = cost.get("throttleStatus") or {}
        available = status.get("currentlyAvailable")
        restore = status.get("restoreRate") or 50
        requested = cost.get("requestedQueryCost") or 0
        if available is not None and available < max(requested, 100):
            wait = (max(requested, 100) - available) / restore
            log.info("query cost bucket low (%s available); pausing %.1fs", available, wait)
            self._sleep(wait)


def _is_throttled(payload: dict[str, Any]) -> bool:
    return any((e.get("extensions") or {}).get("code") == "THROTTLED" for e in payload.get("errors") or [])


def _throttle_wait(payload: dict[str, Any]) -> float:
    cost = (payload.get("extensions") or {}).get("cost") or {}
    status = cost.get("throttleStatus") or {}
    requested = cost.get("requestedQueryCost") or 100
    available = status.get("currentlyAvailable") or 0
    restore = status.get("restoreRate") or 50
    return max(1.0, (requested - available) / restore)
