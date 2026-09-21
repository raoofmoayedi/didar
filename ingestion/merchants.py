"""Search for phone shops and queue candidates for administrator approval.

Search results remain untrusted suggestions. Automatic discovery never probes
candidate shops or creates crawl sources before an administrator approves them.
The explicit inspection helper uses a separate DNS-pinned client for each origin.
"""

import re
import time
import xml.etree.ElementTree as ET
from collections import deque
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from catalog.models import Category, MerchantDiscoveryRun, Source
from catalog.profiles import PROFILES

from .crawlers import CrawlerRegistry
from .discovery import RobotsPolicy
from .http import CrawlError, CrossOriginRedirect, SafeHTTPClient, validate_source_url
from .phone_crawler import is_phone_title, is_product_listing_url
from .services import _prepare

QUERIES = (
    "خرید گوشی موبایل فروشگاه اینترنتی",
    "خرید گوشی سامسونگ شیائومی قیمت تومان",
    "خرید گوشی آیفون فروشگاه",
)
PRODUCT_SELECTOR = 'a[href*="/product/"], a[href*="/product-"], a[href*="/p/"]'
NEXT_SELECTOR = 'a[rel="next"], .pagination a[href], a.next[href]'
HTTP_POLICY = {"timeout_seconds": 8, "retries": 0, "max_response_bytes": 10485760}
MERCHANT_PROBE_SECONDS = 60


def probe_source(url):
    parts = urlsplit(url)
    origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    source = Source(base_url=origin, config=dict(HTTP_POLICY))
    validate_source_url(source, url, resolve=False)
    if parts.port not in {None, 80, 443}:
        raise CrawlError("Discovery accepts only public web ports")
    return source


def robots_client(source):
    client = SafeHTTPClient(source)
    try:
        policy = RobotsPolicy(
            client.get(source.base_url + "/robots.txt", content_types=("text/plain",))
        )
    except CrawlError as error:
        if getattr(error, "status_code", None) not in {404, 410}:
            raise
        policy = RobotsPolicy("")

    def guard(url):
        validate_source_url(source, url, resolve=False)
        if not policy.allows(url):
            raise CrawlError("robots.txt disallows this URL")

    return client, guard


def search_candidates(queries=QUERIES):
    candidates, errors = [], []
    for query in queries:
        links = []
        for origin, path, kind in (
            ("https://www.bing.com", "/search?" + urlencode({"q": query, "format": "rss"}), "rss"),
            ("https://html.duckduckgo.com", "/html/?" + urlencode({"q": query}), "html"),
        ):
            try:
                source = probe_source(origin)
                client, guard = robots_client(source)
                page = client.get(
                    origin + path,
                    content_types=(
                        "text/html",
                        "text/xml",
                        "application/rss+xml",
                        "application/xml",
                    ),
                    url_guard=guard,
                )
                if kind == "rss":
                    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", page, re.I):
                        raise CrawlError("Unsafe search XML")
                    links = [
                        node.text
                        for node in ET.fromstring(page).findall("./channel/item/link")
                        if node.text
                    ]
                else:
                    for anchor in BeautifulSoup(page, "html.parser").select("a.result__a[href]"):
                        target = urljoin(origin, anchor["href"])
                        links.append(parse_qs(urlsplit(target).query).get("uddg", [target])[0])
                if links:
                    break
                raise CrawlError("Search returned no usable results (possibly blocked)")
            except (CrawlError, ValueError, ET.ParseError) as error:
                errors.append({"stage": "search", "url": origin, "error": str(error)})
        for url in links:
            if url not in candidates:
                candidates.append(url)
    return candidates, errors


def directory_candidates(*, limit=12, offset=0):
    """Read a public phone directory; merchant domains are never hard-coded.

    Rotate product and shop pages between runs so the first merchants do not
    monopolize every bounded discovery pass. Only follow declared website links,
    never price/click tracking links or the directory's price data.
    """
    source = probe_source("https://emalls.ir")
    client, guard = robots_client(source)
    errors, results = [], []

    def soup(url):
        return BeautifulSoup(client.get(url, url_guard=guard), "html.parser")

    home = soup(source.base_url + "/")
    category = next(
        (a["href"] for a in home.select("a[href]") if "گوشی موبایل" in a.get_text()), None
    )
    if not category:
        raise CrawlError("Phone directory category link not found")
    listing = soup(urljoin(source.base_url, category))
    products = list(dict.fromkeys(a["href"] for a in listing.select('a[href*="~id~"]')))
    if not products:
        raise CrawlError("Phone directory contains no product links")
    shops = []
    for index in range(min(2, len(products))):
        page = soup(urljoin(source.base_url, products[(offset + index) % len(products)]))
        shops.extend(a["href"] for a in page.select('a.shoplogotitle[href^="/Shop/"]'))
    shops = list(dict.fromkeys(shops))
    if not shops:
        raise CrawlError("Phone directory contains no merchant profiles")
    start = offset % len(shops)
    for path in (shops[start:] + shops[:start])[:limit]:
        url = urljoin(source.base_url, path)
        try:
            page = soup(url)
            for anchor in page.select("a[href]"):
                target = anchor["href"].strip()
                # The profile labels its website with the complete URL. Social,
                # trust seals, app downloads and ads do not use this label.
                if target.startswith(("https://", "http://")) and anchor.get_text(
                    strip=True
                ).rstrip("/") == target.rstrip("/"):
                    probe = probe_source(target)
                    if probe.base_url != source.base_url and target not in results:
                        results.append(target)
        except (CrawlError, ValueError) as error:
            errors.append({"url": url, "stage": "directory", "error": str(error)})
    return results, errors


def _canonical_redirect_source(error):
    """Only an observed HTTPS upgrade or leading-www alias is eligible.

    This does not fetch the destination or authorize an existing source to use
    it. The caller must start a fresh, independently checked merchant probe.
    """
    before = urlsplit(probe_source(error.from_url).base_url)
    candidate = probe_source(error.target_url)
    after = urlsplit(candidate.base_url)
    before_host = before.hostname.lower().rstrip(".")
    after_host = after.hostname.lower().rstrip(".")
    if (
        before_host.removeprefix("www.") != after_host.removeprefix("www.")
        or (before.scheme == "https" and after.scheme != "https")
        or before.port not in {None, 443 if before.scheme == "https" else 80}
        or after.port not in {None, 443 if after.scheme == "https" else 80}
    ):
        raise CrawlError("Merchant redirect is not a safe same-site canonical origin")
    return candidate


def _probe_timeout(deadline):
    remaining = deadline - time.monotonic()
    if remaining < 0.1:
        raise CrawlError("Merchant verification time budget reached")
    return min(HTTP_POLICY["timeout_seconds"], remaining)


def inspect_merchant(urls, *, max_pages=6):
    first = probe_source(urls[0])
    for url in urls:
        validate_source_url(first, url, resolve=False)
    deadline = time.monotonic() + MERCHANT_PROBE_SECONDS
    attempts, seen_origins = list(urls), set()
    for _ in range(4):
        origin = probe_source(attempts[0]).base_url
        if origin in seen_origins:
            raise CrawlError("Merchant canonical redirect loop")
        seen_origins.add(origin)
        _probe_timeout(deadline)
        try:
            return _inspect_merchant(attempts, max_pages=max_pages, deadline=deadline)
        except CrossOriginRedirect as error:
            candidate = _canonical_redirect_source(error)
            attempts = [
                candidate.base_url
                + urlsplit(url).path
                + ("?" + urlsplit(url).query if urlsplit(url).query else "")
                for url in attempts
            ]
            # A product or landing-page redirect can also change the path.
            # robots redirects only select an origin; always fetch that
            # origin's own /robots.txt before touching any product page.
            if urlsplit(error.from_url).path != "/robots.txt":
                attempts.insert(0, error.target_url)
    raise CrawlError("Too many merchant canonical redirects")


def _inspect_merchant(urls, *, max_pages=6, deadline=None):
    deadline = deadline or time.monotonic() + MERCHANT_PROBE_SECONDS
    source = probe_source(urls[0])
    source.config["timeout_seconds"] = _probe_timeout(deadline)
    host = urlsplit(source.base_url).hostname.lower()
    source.adapter = {"www.technolife.com": "technolife", "farnaa.com": "farnaa"}.get(
        host, "phone-jsonld"
    )
    source.config["defaults"] = {"category": "phone"}
    crawler = CrawlerRegistry.get(source.adapter)(source)
    client, guard = robots_client(source)
    queue = deque(dict.fromkeys([*urls, source.base_url + "/"]))
    seen, products, catalogs, errors = set(), [], [], []
    name = host
    while queue and len(seen) < max_pages:
        url = queue.popleft()
        if url in seen:
            continue
        seen.add(url)
        try:
            client.timeout = _probe_timeout(deadline)
            guard(url)
            html = client.get(url, url_guard=guard)
            final_url = client.last_url or url
            soup = BeautifulSoup(html, "html.parser")
            site_name = soup.select_one('meta[property="og:site_name"][content]')
            if site_name and site_name["content"].strip():
                name = site_name["content"].strip()[:150]
            records = []
            try:
                records = list(crawler.parse_html(html, final_url, {"category": "phone"}, {}))
            except (CrawlError, ValueError, KeyError, TypeError):
                pass  # A listing/home page is expected to have no Product.
            for record in records:
                if not is_phone_title(record.get("title", "")):
                    continue
                _prepare(source, record)
                if any(v.get("price") is not None for v in record.get("variants", [])):
                    products.append(final_url)
                    break
            product_links, phone_links = [], []
            for anchor in soup.select("a[href]"):
                target = urljoin(final_url, anchor["href"]).split("#", 1)[0]
                try:
                    guard(target)
                except (CrawlError, ValueError):
                    continue
                label = anchor.get_text(" ", strip=True)
                path = urlsplit(target).path
                if re.search(r"/product(?:/|-)|/p/", path) and not is_product_listing_url(target):
                    if is_phone_title(label) or (
                        not label and re.search(r"mobile|phone", path, re.I)
                    ):
                        product_links.append(target)
                elif is_phone_title(label) or re.search(
                    r"(?:category|shop).*?(?:mobile|phone)", path, re.I
                ):
                    phone_links.append(target)
            if product_links and final_url not in products:
                catalogs.append(final_url)
            for target in [*product_links[:12], *phone_links[:5]]:
                if target not in seen and target not in queue and len(queue) < 40:
                    queue.append(target)
        except CrossOriginRedirect as error:
            # A broken product link must not discard offers already verified
            # on this origin, or prevent other queued products being checked.
            try:
                _canonical_redirect_source(error)
            except CrawlError as rejected:
                errors.append({"url": url, "error": str(rejected)})
            else:
                if not products:
                    raise
                errors.append({"url": url, "error": str(error)})
        except (CrawlError, ValueError, KeyError, TypeError) as error:
            errors.append({"url": url, "error": str(error)})
            if time.monotonic() >= deadline:
                break
    if not products:
        raise CrawlError(
            "No verified phone offers within probe budget"
            + (": " + errors[0]["error"] if errors else "")
        )
    return source, name, list(dict.fromkeys(products)), list(dict.fromkeys(catalogs)), errors


def register_merchant(probe, name, products, catalogs):
    """Refresh a previously configured source, never admit a new merchant.

    New shops must go through the suggestion approval service. Retain this
    helper for explicit maintenance of legacy configured phone sources.
    """
    # Serialize with the crawl's source lock; never modify a live worker's config.
    with transaction.atomic():
        source = (
            Source.objects.select_for_update()
            .filter(base_url=probe.base_url, config__defaults__category="phone")
            .first()
        )
        if source:
            if not source.enabled or not source.store.is_active:
                return source, "disabled"
            if source.crawl_lease_expires_at and source.crawl_lease_expires_at > timezone.now():
                return source, "leased"
        else:
            raise CrawlError(
                "New merchants require administrator approval through site suggestions"
            )
        config = {**HTTP_POLICY, **source.config}
        config.setdefault("defaults", {"category": "phone"})
        config.setdefault("allow_structured_identity", True)
        config["phone_only"] = True
        existing = {
            entry["url"] if isinstance(entry, dict) else entry: entry
            for entry in config.get("urls", [])
        }
        # Preserve per-product overrides from manually configured sources.
        config["urls"] = [existing.get(url, url) for url in dict.fromkeys([*products, *existing])][
            :500
        ]
        if catalogs and "discovery" not in config:
            config["discovery"] = {
                "catalogs": catalogs,
                "product_selector": PRODUCT_SELECTOR,
                "next_selector": NEXT_SELECTOR,
                "max_pages": 10,
                "max_products": 60,
            }
        config["merchant_discovery"] = {
            "discovered_at": timezone.now().isoformat(),
            "method": "web_search_and_phone_offer_verification",
        }
        source.config = config
        source.save()
        return source, "ready"


def discover_merchants(*, force=False, max_stores=12):
    from .site_suggestions import normalize_site_url, submit_site_suggestion

    if not 1 <= max_stores <= 30:
        raise ValueError("max_stores must be between 1 and 30")
    now = timezone.now()
    deadline = time.monotonic() + 1100
    profile = PROFILES["phone"]
    Category.objects.get_or_create(
        slug="phone", defaults={"name": profile["name"], "icon": profile["icon"]}
    )
    with transaction.atomic():
        Category.objects.select_for_update().get(slug="phone")
        latest = MerchantDiscoveryRun.objects.order_by("-pk").first()
        if (
            latest
            and latest.status == "running"
            and latest.started_at > now - timedelta(minutes=30)
        ):
            return {"status": "running", "run_id": latest.pk}
        if latest and latest.status == "running":
            latest.status, latest.finished_at = "failed", now
            latest.errors = [*latest.errors, {"error": "Previous discovery worker expired"}]
            latest.save()
        if latest and not force and latest.started_at > now - timedelta(hours=6):
            return {"status": "not_due", "run_id": latest.pk}
        run = MerchantDiscoveryRun.objects.create()
    try:
        candidates = []
        try:
            directory, errors = directory_candidates(
                limit=max_stores, offset=(run.pk - 1) * max_stores
            )
            candidates = directory
            run.errors.extend(errors)
        except (CrawlError, ValueError) as error:
            run.errors.append({"stage": "directory", "error": str(error)})
        if len(candidates) < max_stores:
            search, errors = search_candidates()
            candidates = list(dict.fromkeys([*candidates, *search]))
            run.errors.extend(errors)
        groups = {}
        for url in candidates:
            try:
                normalized, _, domain = normalize_site_url(url)
                groups.setdefault(domain, normalized)
            except (ValidationError, CrawlError, ValueError) as error:
                run.errors.append({"url": str(url), "error": str(error)})
        run.candidates = list(groups.values())[:max_stores]
        run.save(update_fields=["candidates", "errors"])
        category = Category.objects.get(slug="phone")
        for url in run.candidates:
            if time.monotonic() >= deadline:
                run.errors.append(
                    {
                        "stage": "budget",
                        "error": "Discovery time budget reached; remaining candidates deferred",
                    }
                )
                break
            try:
                _, _, domain = normalize_site_url(url)
                suggestion = submit_site_suggestion(
                    name=domain[:150],
                    url=url,
                    category=category,
                    notes="کشف خودکار از جست‌وجوی وب؛ محتوای فروشگاه هنوز بررسی یا کرال نشده است.",
                    submitted_via="discovery",
                )
                run.sources.append(
                    {"suggestion_id": suggestion.pk, "key": domain, "status": "pending"}
                )
            except ValidationError as error:
                if getattr(error, "code", None) in {"duplicate_suggestion", "configured_domain"}:
                    run.sources.append({"key": domain, "status": "already_known"})
                else:
                    run.errors.append({"url": url, "stage": "suggest", "error": str(error)})
            except (CrawlError, ValueError, KeyError, TypeError) as error:
                run.errors.append({"url": url, "stage": "suggest", "error": str(error)})
            run.save(update_fields=["sources", "errors"])
        run.status = ("partial" if run.errors else "success") if run.sources else "failed"
    except Exception as error:
        run.errors.append({"stage": "discovery", "error": str(error)})
        run.status = "failed"
    finally:
        run.finished_at = timezone.now()
        run.save()
    return {
        "status": run.status,
        "run_id": run.pk,
        "candidates": len(run.candidates),
        "sources": run.sources,
        "errors": run.errors,
    }
