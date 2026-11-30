"""GraphQL client behaviour with a mocked transport (httpx.MockTransport); no network."""

import httpx
import pytest

from shopify_audit.shopify.client import ReadError, ShopifyGraphQLClient, WriteError
from shopify_audit.shopify.gateway import ShopifyGateway

TOKEN = "shp" + "at_" + "0123456789abcdef" * 2  # fake; split so secret scanners ignore it
THROTTLED = {"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}],
             "extensions": {"cost": {"requestedQueryCost": 100,
                                     "throttleStatus": {"currentlyAvailable": 10, "restoreRate": 50}}}}


def client(responses, sleeps=None):
    calls = []

    def handler(request):
        calls.append(request)
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    c = ShopifyGraphQLClient("t.myshopify.com", TOKEN, "2026-10", transport=httpx.MockTransport(handler),
                             sleep=(sleeps.append if sleeps is not None else (lambda s: None)))
    return c, calls


def ok(data):
    return httpx.Response(200, json={"data": data})


def test_token_only_in_header():
    c, calls = client([ok({"x": 1})])
    assert c.read("{x}") == {"x": 1}
    assert calls[0].headers["X-Shopify-Access-Token"] == TOKEN
    assert TOKEN not in str(calls[0].url)


def test_read_retries_with_backoff_on_429_5xx_network_and_throttle():
    sleeps = []
    c, calls = client([httpx.Response(429, headers={"Retry-After": "2"}), httpx.Response(502),
                       httpx.ConnectError("boom"), httpx.Response(200, json=THROTTLED), ok({"x": 1})], sleeps)
    assert c.read("{x}") == {"x": 1}
    assert len(calls) == 5
    assert sleeps[0] >= 2 and sleeps == sorted(sleeps)  # backoff grows


def test_read_gives_up_after_max_attempts():
    c, _ = client([httpx.Response(503)] * 5)
    with pytest.raises(ReadError, match="after 5 attempts"):
        c.read("{x}")


def test_read_graphql_error_not_retried():
    c, calls = client([httpx.Response(200, json={"errors": [{"message": "Field 'nope' doesn't exist"}]})])
    with pytest.raises(ReadError):
        c.read("{nope}")
    assert len(calls) == 1


def test_proactive_pause_when_bucket_low():
    sleeps = []
    body = {"data": {"x": 1}, "extensions": {"cost": {"requestedQueryCost": 50,
                                                      "throttleStatus": {"currentlyAvailable": 20, "restoreRate": 50}}}}
    c, _ = client([httpx.Response(200, json=body)], sleeps)
    c.read("{x}")
    assert sleeps and sleeps[0] == pytest.approx(1.6)


@pytest.mark.parametrize("resp", [httpx.Response(502), httpx.ConnectError("reset"), httpx.Response(200, json=THROTTLED)])
def test_write_is_sent_once_and_never_retried(resp):
    c, calls = client([resp, ok({})])
    with pytest.raises(WriteError):
        c.write("mutation {x}", {}, "productUpdate")
    assert len(calls) == 1


def test_write_user_errors_raise():
    c, _ = client([ok({"productUpdate": {"userErrors": [{"field": ["handle"], "message": "taken"}]}})])
    with pytest.raises(WriteError, match="taken"):
        c.write("m", {}, "productUpdate")


def test_errors_never_contain_the_token():
    c, _ = client([httpx.Response(401, text=f"Invalid API key or access token (unrecognized login): {TOKEN}")])
    with pytest.raises(ReadError) as e:
        c.read("{x}")
    assert TOKEN not in str(e.value)


def test_gateway_parses_and_paginates_products():
    node = {"id": "gid://shopify/Product/1", "title": "T", "handle": "t", "descriptionHtml": "", "vendor": "V",
            "productType": "Jakke", "tags": ["a"], "status": "ARCHIVED", "publishedAt": None,
            "seo": {"title": None, "description": None},
            "options": [{"name": "Farge", "optionValues": [{"name": "Svart"}]}],
            "metafields": {"nodes": [{"namespace": "custom", "key": "k", "value": "v"}]},
            "collections": {"nodes": [{"id": "c", "title": "C", "handle": "c", "ruleSet": None}]},
            "resourcePublications": {"nodes": [{"isPublished": True, "publication": {"id": "p1"}},
                                               {"isPublished": False, "publication": {"id": "p2"}}]},
            "media": {"nodes": [{"id": "m", "alt": None, "mediaContentType": "IMAGE",
                                 "image": {"url": "u", "width": 1, "height": 1}},
                                {"id": "vid", "mediaContentType": "VIDEO"}]},
            "variants": {"nodes": [{"id": "v", "title": "Svart", "sku": None, "price": "1.00",
                                    "selectedOptions": [{"name": "Farge", "value": "Svart"}],
                                    "media": {"nodes": [{"id": "m"}]}}]}}
    page1 = ok({"products": {"pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": [node]}})
    page2 = ok({"products": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                             "nodes": [{**node, "id": "gid://shopify/Product/2"}]}})
    c, calls = client([page1, page2])
    products = ShopifyGateway(c).archived_products()
    assert [p.id for p in products] == ["gid://shopify/Product/1", "gid://shopify/Product/2"]
    p = products[0]
    assert p.publication_ids == ["p1"] and p.metafields == {"custom.k": "v"} and len(p.media) == 1
    assert p.variants[0].media_ids == ["m"] and p.options == [("Farge", ["Svart"])]
    assert b'"status:archived"' in calls[0].content or b"status:archived" in calls[0].content
