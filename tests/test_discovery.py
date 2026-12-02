import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from ingestion.discovery import RobotsPolicy, discover_product_urls
from ingestion.http import CrawlError, SafeHTTPClient

BASE = "https://shop.example"


class StatusError(CrawlError):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status_code = status


class MockHTTP:
    def __init__(self, routes):
        self.routes = {BASE + "/robots.txt": "User-agent: *\nAllow: /", **routes}
        self.calls = []

    def get(self, url, *, content_types=None, url_guard=None):
        if url_guard:
            url_guard(url)
        self.calls.append(url)
        result = self.routes[url]
        if isinstance(result, Exception):
            raise result
        if isinstance(result, tuple):
            destination, result = result
            if url_guard:
                url_guard(destination)
        return result


def source(config, *, base=BASE, allow_private=False):
    return SimpleNamespace(
        base_url=base,
        allow_private_hosts=allow_private,
        config={"discovery": config, "retries": 0, "timeout_seconds": 2},
    )


def catalog_config(**kwargs):
    return {
        "catalogs": [
            {"url": BASE + "/catalog", "category": "phone", "attributes": {"package": "standard"}}
        ],
        "product_selector": "a.product",
        "next_selector": "a.next",
        **kwargs,
    }


def test_published_catalog_sitemaps_find_only_allowed_category_listings():
    client = MockHTTP({
        BASE + "/robots.txt": "User-agent: *\nDisallow: /category/phone/blocked\nDisallow: /*?",
        BASE + "/listings.xml": (
            "<sitemapindex><sitemap><loc>/brands.xml</loc></sitemap></sitemapindex>"
        ),
        BASE + "/brands.xml": """<urlset>
            <url><loc>/category/phone/brand-a</loc></url>
            <url><loc>/category/phone/brand-a</loc></url>
            <url><loc>/category/laptop/brand-a</loc></url>
            <url><loc>/category/phone?page=2</loc></url>
            <url><loc>/category/phone/blocked</loc></url>
        </urlset>""",
        BASE + "/category/phone/brand-a": (
            '<a class="product" href="/p/1">One</a>'
            '<a class="product" href="/p/2?tracking=1">Tracked</a>'
        ),
    })
    result = discover_product_urls(source({
        "catalog_sitemaps": [{"url": BASE + "/listings.xml", "category": "phone"}],
        "catalog_url_patterns": ["/category/phone", "/category/phone/*"],
        "product_url_patterns": ["/p/*"],
        "product_selector": "a.product",
        "queryless": True,
    }), client)
    assert result["entries"] == [{"url": BASE + "/p/1", "category": "phone"}]
    assert result["coverage"]["catalog_sitemap_pages"] == 2
    assert result["coverage"]["catalog_pages"] == 1
    assert result["coverage"]["robots_blocked_catalogs"] == 1
    assert result["coverage"]["scope_limits"] == ["robots_catalogs"]
    assert not result["errors"]
    assert client.calls == [
        BASE + "/robots.txt", BASE + "/listings.xml", BASE + "/brands.xml",
        BASE + "/category/phone/brand-a",
    ]
    with pytest.raises(CrawlError, match="query URLs"):
        result["url_guard"](BASE + "/p/1?tracking=1")


def test_phone_only_discovery_filters_accessories_before_spending_fetch_budget():
    merchant = source(catalog_config())
    merchant.config["phone_only"] = True
    client = MockHTTP(
        {
            BASE + "/catalog": """
        <a class="product" href="/p/phone">گوشی موبایل مدل Alpha</a>
        <a class="product" href="/p/cover">قاب گوشی موبایل</a>
        <a class="product" href="/p/laptop">لپ تاپ</a>
        <a class="product" href="/p/image"><img alt="گوشی موبایل مدل Beta"></a>
    """
        }
    )
    result = discover_product_urls(merchant, client)
    assert [entry["url"] for entry in result["entries"]] == [BASE + "/p/phone", BASE + "/p/image"]
    assert result["coverage"]["filtered_non_phone_links"] == 2
    assert not result["errors"]


def test_legacy_phone_selector_does_not_spend_product_quota_on_category_navigation():
    from ingestion.merchants import PRODUCT_SELECTOR

    merchant = source(catalog_config(product_selector=PRODUCT_SELECTOR, max_products=1))
    merchant.config["phone_only"] = True
    client = MockHTTP(
        {
            BASE + "/catalog": """
        <a href="/product-category/mobile/samsung/">گوشی موبایل سامسونگ</a>
        <a href="/product-tag/mobile/">گوشی موبایل</a>
        <a href="/product/real-phone">گوشی موبایل مدل Alpha</a>
    """
        }
    )
    result = discover_product_urls(merchant, client)
    assert [e["url"] for e in result["entries"]] == [BASE + "/product/real-phone"]
    assert result["coverage"]["filtered_catalog_links"] == 2
    assert not result["errors"]


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/product-category/mobile/", True),
        ("/product-tag/mobile/", True),
        ("/PRODUCT-CATEGORY/mobile/", True),
        ("/product%2Dcategory/mobile/", True),
        ("/product-1234/", False),
        ("/product/phone/", False),
        ("/p/phone/", False),
    ],
)
def test_phone_taxonomy_path_detection(path, expected):
    from ingestion.phone_crawler import is_product_listing_url

    assert is_product_listing_url(BASE + path) is expected


def test_catalog_product_patterns_filter_other_categories_and_guard_product_redirects():
    client = MockHTTP(
        {
            BASE + "/catalog": """
            <a class="product" href="/product/10/mobile/phone">Phone</a>
            <a class="product" href="/product/20/speaker/promo">Speaker</a>
            """
        }
    )
    result = discover_product_urls(
        source(catalog_config(product_url_patterns=["/product/[0-9]*/mobile/*"])), client
    )
    assert [entry["url"] for entry in result["entries"]] == [BASE + "/product/10/mobile/phone"]
    assert result["coverage"]["filtered_product_links"] == 1
    assert not result["errors"]
    with pytest.raises(CrawlError, match="product scope"):
        result["url_guard"](BASE + "/product/20/speaker/promo")


def test_category_scope_blocks_unrelated_pagination_and_redirect_before_fetching():
    client = MockHTTP(
        {
            BASE + "/catalog": '<a class="product" href="/p/1">Phone</a>'
            '<a class="next" href="?page=2">Next</a>'
            '<a class="next" href="/audio?page=2">Wrong category</a>',
            BASE + "/catalog?page=2": (
                BASE + "/audio",
                '<a class="product" href="/p/speaker">Speaker</a>',
            ),
        }
    )
    result = discover_product_urls(
        source(catalog_config(catalog_url_patterns=["/catalog"])), client
    )
    assert [entry["url"] for entry in result["entries"]] == [BASE + "/p/1"]
    assert BASE + "/audio?page=2" not in client.calls
    assert len(result["errors"]) == 2
    assert all("category scope" in error["error"] for error in result["errors"])
    assert not result["coverage"]["complete_within_configured_scope"]


def test_category_scope_allows_only_observed_pagination_and_retains_overrides():
    client = MockHTTP(
        {
            BASE + "/catalog": '<a class="product" href="/p/1">A</a>'
            '<a class="next" href="?page=4">Observed page</a>',
            BASE + "/catalog?page=4": '<a class="product" href="/p/2">B</a>',
        }
    )
    result = discover_product_urls(
        source(catalog_config(catalog_url_patterns=["/catalog"])), client
    )
    assert len(result["entries"]) == 2
    assert all(entry["category"] == "phone" for entry in result["entries"])
    assert client.calls == [BASE + "/robots.txt", BASE + "/catalog", BASE + "/catalog?page=4"]
    assert result["coverage"]["complete_within_configured_scope"]


def test_explicitly_blocked_pagination_is_a_reported_scope_limit_without_retry_error():
    client = MockHTTP(
        {
            BASE + "/robots.txt": "User-agent: *\nDisallow: /catalog?page=",
            BASE + "/catalog": '<a class="product" href="/p/1">A</a>'
            '<a class="next" href="?page=2">Next</a>'
            '<a class="next" href="?page=2">Repeated next link</a>',
        }
    )
    result = discover_product_urls(source(catalog_config(skip_disallowed_pagination=True)), client)
    assert len(result["entries"]) == 1
    assert client.calls == [BASE + "/robots.txt", BASE + "/catalog"]
    assert result["coverage"]["robots_blocked_pagination"] == 1
    assert result["coverage"]["robots_blocked"] == 1
    assert not result["coverage"]["complete_within_configured_scope"]
    assert not result["errors"]


def test_catalog_pagination_cycles_fragments_and_query_meaning():
    client = MockHTTP(
        {
            BASE
            + "/catalog": '<a class="product" href="/p/1#photo">A</a><a class="product" href="/p/1#specs">A</a><a class="next" href="?page=2">Next</a>',
            BASE
            + "/catalog?page=2": '<a class="product" href="/p/2?a=1&b=2">B</a><a class="product" href="/p/2?b=2&a=1">B variant</a><a class="next" href="/catalog">Previous</a>',
        }
    )
    result = discover_product_urls(source(catalog_config()), client)
    assert [entry["url"] for entry in result["entries"]] == [
        BASE + "/p/1",
        BASE + "/p/2?a=1&b=2",
        BASE + "/p/2?b=2&a=1",
    ]
    assert all(entry["category"] == "phone" for entry in result["entries"])
    assert result["entries"][0]["attributes"] == {"package": "standard"}
    assert result["coverage"]["catalog_pages"] == 2
    assert result["coverage"]["complete_within_configured_scope"]
    assert not result["errors"]
    assert len(client.calls) == 3


@pytest.mark.parametrize(("limit", "value"), [("max_pages", 1), ("max_products", 1)])
def test_hitting_exact_limit_never_claims_complete(limit, value):
    client = MockHTTP({BASE + "/catalog": '<a class="product" href="/p/1">A</a>'})
    result = discover_product_urls(source(catalog_config(**{limit: value})), client)
    assert len(result["entries"]) == 1
    assert result["coverage"]["truncated"]
    assert not result["coverage"]["complete_within_configured_scope"]


@pytest.mark.parametrize(
    "override",
    [
        {"max_pages": 1001},
        {"max_pages": 0},
        {"max_products": 5001},
        {"max_products": True},
        {"product_selector": "a["},
        {"next_selector": "a["},
        {"product_selector": ""},
        {"respect_robots": False},
    ],
)
def test_bad_configuration_or_selector_is_not_silent(override):
    client = MockHTTP({})
    result = discover_product_urls(source(catalog_config(**override)), client)
    assert result["errors"] and not result["coverage"]["complete_within_configured_scope"]
    assert client.calls == []


def test_a_failed_seed_and_empty_selector_result_do_not_hide_other_seed_products():
    config = catalog_config(
        catalogs=[BASE + "/bad", BASE + "/empty", {"url": BASE + "/ok", "category": "watch"}]
    )
    client = MockHTTP(
        {
            BASE + "/bad": CrawlError("timeout"),
            BASE + "/empty": "<main>No matching cards</main>",
            BASE + "/ok": '<a class="product" href="/p/watch">Watch</a>',
        }
    )
    result = discover_product_urls(source(config), client)
    assert result["entries"] == [{"url": BASE + "/p/watch", "category": "watch"}]
    assert len(result["errors"]) == 2
    assert result["coverage"]["pages_attempted"] == 3
    assert result["coverage"]["pages_fetched"] == 2
    assert not result["coverage"]["complete_within_configured_scope"]


def test_robots_longest_allow_rule_and_guard_block_product_and_redirect():
    client = MockHTTP(
        {
            BASE + "/robots.txt": "User-agent: *\nDisallow: /\nAllow: /catalog\nAllow: /p/allowed$",
            BASE
            + "/catalog": '<a class="product" href="/p/allowed">Yes</a><a class="product" href="/p/blocked">No</a>',
        }
    )
    result = discover_product_urls(source(catalog_config()), client)
    assert [entry["url"] for entry in result["entries"]] == [BASE + "/p/allowed"]
    assert result["coverage"]["robots_blocked"] == 1
    with pytest.raises(CrawlError, match="robots.txt"):
        result["url_guard"](BASE + "/p/blocked")
    with pytest.raises(CrawlError, match="same scheme"):
        result["url_guard"]("http://127.0.0.1/private")


def test_robots_specific_agent_wildcards_end_anchor_and_encoded_paths():
    policy = RobotsPolicy(
        "User-agent: *\nDisallow: /\nUser-agent: DigitalMarketBot\nAllow: /\n"
        "Disallow: /private/*\nAllow: /private/public$\nDisallow: /محصول/ممنوع\n"
        "Disallow: /q?secret=\n"
    )
    assert policy.allows(BASE + "/catalog")
    assert not policy.allows(BASE + "/private/item")
    assert policy.allows(BASE + "/private/public")
    assert not policy.allows(BASE + "/private/public/child")
    assert not policy.allows(BASE + quote("/محصول/ممنوع", safe="/"))
    assert not policy.allows(BASE + "/q?secret=1")
    assert policy.allows(BASE + "/qXsecret=1")


@pytest.mark.parametrize("status", [404, 410, 403, 503])
def test_robots_status_handling_is_fail_closed_except_document_absence(status):
    client = MockHTTP(
        {
            BASE + "/robots.txt": StatusError(status),
            BASE + "/catalog": '<a class="product" href="/p/1">A</a>',
        }
    )
    result = discover_product_urls(source(catalog_config()), client)
    assert bool(result["entries"]) is (status in {404, 410})
    assert result["coverage"]["complete_within_configured_scope"] is (status in {404, 410})
    if status not in {404, 410}:
        assert client.calls == [BASE + "/robots.txt"]
        with pytest.raises(CrawlError, match="unavailable"):
            result["url_guard"](BASE + "/p/1")


def test_sitemap_index_recursion_cycles_and_explicit_product_patterns():
    client = MockHTTP(
        {
            BASE
            + "/map.xml": '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>/child.xml</loc></sitemap></sitemapindex>',
            BASE
            + "/child.xml": "<sitemapindex><sitemap><loc>/map.xml</loc></sitemap><sitemap><loc>/products.xml</loc></sitemap></sitemapindex>",
            BASE
            + "/products.xml": "<urlset><url><loc>/category/phone</loc></url><url><loc>/products/1?color=blue</loc></url><url><loc>/products/2</loc></url></urlset>",
        }
    )
    config = {
        "sitemaps": [{"url": BASE + "/map.xml", "category": "phone"}],
        "product_url_patterns": ["/products/*"],
    }
    result = discover_product_urls(source(config), client)
    assert [entry["url"] for entry in result["entries"]] == [
        BASE + "/products/1?color=blue",
        BASE + "/products/2",
    ]
    assert all(entry["category"] == "phone" for entry in result["entries"])
    assert result["coverage"]["sitemap_pages"] == 3
    assert result["coverage"]["complete_within_configured_scope"]


@pytest.mark.parametrize(
    "xml",
    [
        "<not-a-sitemap/>",
        "<urlset>",
        '<!DOCTYPE x [<!ENTITY bad "attack">]><urlset/>',
        "<urlset><url><loc>/category/phone</loc></url></urlset>",
    ],
)
def test_bad_xml_or_pattern_that_selects_nothing_is_incomplete(xml):
    config = {"sitemaps": [BASE + "/map.xml"], "product_url_patterns": ["/products/*"]}
    result = discover_product_urls(source(config), MockHTTP({BASE + "/map.xml": xml}))
    assert result["errors"]
    assert not result["coverage"]["complete_within_configured_scope"]


def test_sitemap_requires_filter_and_never_follows_external_hosts():
    client = MockHTTP({})
    result = discover_product_urls(source({"sitemaps": [BASE + "/map.xml"]}), client)
    assert result["errors"] and client.calls == []
    client = MockHTTP(
        {
            BASE
            + "/map.xml": "<sitemapindex><sitemap><loc>http://169.254.169.254/private.xml</loc></sitemap></sitemapindex>"
        }
    )
    result = discover_product_urls(
        source({"sitemaps": [BASE + "/map.xml"], "product_url_patterns": ["/p/*"]}), client
    )
    assert not result["entries"] and result["errors"]
    assert all(url.startswith(BASE) for url in client.calls)


def test_conflicting_categories_for_same_product_are_not_guessed():
    config = catalog_config(
        catalogs=[
            {"url": BASE + "/phone", "category": "phone"},
            {"url": BASE + "/watch", "category": "watch"},
        ]
    )
    page = '<a class="product" href="/p/same">Same</a>'
    result = discover_product_urls(
        source(config), MockHTTP({BASE + "/phone": page, BASE + "/watch": page})
    )
    assert result["entries"] == []
    assert any("Conflicting product" in error["error"] for error in result["errors"])


def test_relative_links_follow_redirect_destination_and_safe_html_base():
    config = catalog_config()
    client = MockHTTP(
        {BASE + "/catalog": (BASE + "/moved/catalog/", '<a class="product" href="item">A</a>')}
    )
    result = discover_product_urls(source(config), client)
    assert result["entries"][0]["url"] == BASE + "/moved/catalog/item"
    client = MockHTTP(
        {BASE + "/catalog": '<base href="/correct/"><a class="product" href="item">A</a>'}
    )
    assert (
        discover_product_urls(source(config), client)["entries"][0]["url"] == BASE + "/correct/item"
    )


def test_unicode_paths_patterns_and_query_values_have_consistent_encoding():
    product = "/محصول/گوشی?رنگ=آبی&x=1"
    config = {"sitemaps": [BASE + "/map.xml"], "product_url_patterns": ["/محصول/*"]}
    client = MockHTTP(
        {
            BASE + "/map.xml": "<urlset><url><loc>"
            + product.replace("&", "&amp;")
            + "</loc></url></urlset>",
        }
    )
    result = discover_product_urls(source(config), client)
    assert result["entries"] == [{"url": BASE + quote(product, safe="/?=&")}]
    assert result["coverage"]["complete_within_configured_scope"]


@pytest.fixture
def local_http():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            responses = {
                "/robots.txt": (
                    "text/plain",
                    "User-agent: *\nAllow: /\nDisallow: /forbidden\nDisallow: /blocked-product",
                ),
                "/catalog": (
                    "text/html",
                    '<a class="product" href="/product/1#image">A</a><a class="next" href="/catalog?page=2">Next</a>',
                ),
                "/catalog?page=2": (
                    "text/html",
                    '<a class="product" href="/product/2">B</a><a class="product" href="/blocked-product">No</a>',
                ),
                "/map.xml": (
                    "application/xml",
                    "<sitemapindex><sitemap><loc>/products.xml</loc></sitemap></sitemapindex>",
                ),
                "/products.xml": (
                    "application/xml",
                    "<urlset><url><loc>/product/3</loc></url><url><loc>/category</loc></url></urlset>",
                ),
            }
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/forbidden")
                self.end_headers()
                return
            if self.path not in responses:
                self.send_response(404)
                self.end_headers()
                return
            content_type, text = responses[self.path]
            payload = text.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_real_local_http_catalog_and_nested_sitemap_respect_robots(local_http):
    base, calls = local_http
    store = source(
        {
            "catalogs": [{"url": base + "/catalog", "category": "phone"}],
            "product_selector": "a.product",
            "next_selector": "a.next",
            "sitemaps": [{"url": base + "/map.xml", "category": "watch"}],
            "product_url_patterns": ["/product/*"],
        },
        base=base,
        allow_private=True,
    )
    result = discover_product_urls(store, SafeHTTPClient(store))
    assert {entry["url"] for entry in result["entries"]} == {
        base + f"/product/{i}" for i in (1, 2, 3)
    }
    assert result["coverage"]["pages_fetched"] == 4
    assert result["coverage"]["robots_blocked"] == 1
    assert not result["coverage"]["complete_within_configured_scope"]
    assert "/blocked-product" not in calls


def test_real_http_robots_guard_blocks_redirect_before_network_fetch(local_http):
    base, calls = local_http
    store = source(
        {"catalogs": [base + "/redirect"], "product_selector": "a.product"},
        base=base,
        allow_private=True,
    )
    result = discover_product_urls(store, SafeHTTPClient(store))
    assert result["errors"] and not result["entries"]
    assert "/redirect" in calls and "/forbidden" not in calls


def test_real_http_private_network_remains_rejected_without_explicit_allow(local_http):
    base, calls = local_http
    store = source({"catalogs": [base + "/catalog"], "product_selector": "a.product"}, base=base)
    result = discover_product_urls(store, SafeHTTPClient(store))
    assert result["errors"] and calls == []
