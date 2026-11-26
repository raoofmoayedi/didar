"""Bounded discovery within administrator-configured catalog/sitemap scope.

This module returns candidates, not a claim about an entire merchant catalog.
The supplied HTTP client must enforce checked-IP connections and invoke the
provided url_guard before every request, including redirect destinations.
"""

import fnmatch
import re
import xml.etree.ElementTree as ET
from collections import deque
from copy import deepcopy
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import soupsieve
from bs4 import BeautifulSoup

from .http import CrawlError, validate_source_url

AGENT = "DigitalMarketBot"
HTML_TYPES = ("text/html", "application/xhtml+xml")
XML_TYPES = (
    "application/xml",
    "text/xml",
    "application/sitemap+xml",
    "application/gzip",
    "application/x-gzip",
    "application/octet-stream",
)
TEXT_TYPES = ("text/plain",)
OVERRIDES = {"category", "brand", "model", "attributes", "currency", "registration"}


def _canonical(source, value, base=None):
    if not isinstance(value, str) or not value.strip():
        raise CrawlError("A discovered link must contain a URL")
    value = value.strip()
    if any(ord(char) < 32 for char in value) or "\\" in value:
        raise CrawlError("Control characters and backslashes are forbidden in URLs")
    url = urljoin(base or source.base_url, value)
    parts, _ = validate_source_url(source, url, resolve=False)
    host = parts.hostname.lower().rstrip(".")
    host = f"[{host}]" if ":" in host else host
    default_port = 443 if parts.scheme == "https" else 80
    authority = host if parts.port in {None, default_port} else f"{host}:{parts.port}"
    path = quote(parts.path or "/", safe="/:@!$&'()*+,;=-._~%")
    query = quote(parts.query, safe="/?:@!$&'()*+,;=-._~%")
    url = urlunsplit((parts.scheme.lower(), authority, path, query, ""))
    if len(url) > 1000:
        raise CrawlError("Discovered URL exceeds the catalog's 1000-character limit")
    return url


def _robots_path(value):
    """Decode unreserved octets only; encoded slash remains a different path."""
    value = quote(value, safe="/?:@!$&'()*+,;=-._~%")

    def replace(match):
        char = chr(int(match[0][1:], 16))
        return char if char.isascii() and (char.isalnum() or char in "-._~") else match[0].upper()

    return re.sub(r"%[0-9a-fA-F]{2}", replace, value)


def _wildcard(text, pattern):
    # A small wildcard-only matcher: robots '?' and '[' are literals, unlike glob.
    i = j = 0
    star = -1
    mark = 0
    while i < len(text):
        if j < len(pattern) and pattern[j] != "*" and pattern[j] == text[i]:
            i += 1
            j += 1
        elif j < len(pattern) and pattern[j] == "*":
            star = j
            mark = i
            j += 1
        elif star >= 0:
            mark += 1
            i = mark
            j = star + 1
        else:
            return False
    return all(char == "*" for char in pattern[j:])


class RobotsPolicy:
    """Relevant user-agent groups and longest-match Allow/Disallow precedence."""

    def __init__(self, text):
        groups = []
        agents, rules = [], []
        had_directive = False
        for raw_line in text.splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, value = (part.strip() for part in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if had_directive:
                    groups.append((agents, rules))
                    agents, rules = [], []
                    had_directive = False
                agents.append(value.lower())
            elif key in {"allow", "disallow"} and agents:
                had_directive = True
                if value:
                    if len(value) > 2048:
                        raise CrawlError("robots.txt contains an oversized rule")
                    rules.append((_robots_path(value), key == "allow"))
            elif agents:
                had_directive = True
        if agents:
            groups.append((agents, rules))
        matched = []
        for agents, rules in groups:
            lengths = [
                len(agent) if agent != "*" else 0
                for agent in agents
                if agent and (agent == "*" or agent in AGENT.lower())
            ]
            if lengths:
                matched.append((max(lengths), rules))
        specificity = max((size for size, _ in matched), default=-1)
        self.rules = [rule for size, rules in matched if size == specificity for rule in rules]

    def allows(self, url):
        parts = urlsplit(url)
        path = _robots_path(parts.path or "/") + (
            "?" + _robots_path(parts.query) if parts.query else ""
        )
        matches = []
        for rule, allowed in self.rules:
            anchored = rule.endswith("$")
            pattern = rule[:-1] if anchored else rule + "*"
            if _wildcard(path, pattern):
                octets = re.sub(r"%[0-9A-Fa-f]{2}", "x", rule.replace("*", "").rstrip("$"))
                matches.append((len(octets), allowed))
        return max(matches, default=(0, True))[1]


def _positive_limit(config, name, default, absolute):
    value = config.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= absolute:
        raise CrawlError(f"{name} must be an integer between 1 and {absolute}")
    return value


def _url_patterns(config, name, fallback=None):
    value = config.get(name, [] if fallback is None else fallback)
    patterns = [value] if isinstance(value, str) else value
    if not isinstance(patterns, list) or any(
        not isinstance(pattern, str) or not pattern.strip() for pattern in patterns
    ):
        raise CrawlError(f"{name} must contain nonempty glob patterns")
    return [quote(pattern.strip(), safe="/?:@!$&'()*+,;=-._~%[]") for pattern in patterns]


def _matches_patterns(url, patterns):
    return not patterns or any(
        fnmatch.fnmatchcase(url if "://" in pattern else urlsplit(url).path, pattern)
        for pattern in patterns
    )


class _Discovery:
    def __init__(self, source, client):
        self.source = source
        self.client = client
        self.errors = []
        self.products = {}
        self.rejected_products = set()
        self.blocked_catalogs = set()
        self.queue = deque()
        self.queued = {}
        self.policy = None
        self.coverage = {
            "scope": "configured_catalogs_and_sitemaps",
            "catalog_pages": 0,
            "sitemap_pages": 0,
            "catalog_sitemap_pages": 0,
            "pages_attempted": 0,
            "pages_fetched": 0,
            "discovered_products": 0,
            "robots_blocked": 0,
            "robots_blocked_pagination": 0,
            "robots_blocked_catalogs": 0,
            "duplicate_links": 0,
            "truncated": False,
            "scope_limits": [],
            "complete_within_configured_scope": False,
        }

    def error(self, url, error, *, kind="discovery"):
        entry = {"url": url, "error": str(error), "kind": kind}
        if entry not in self.errors:
            self.errors.append(entry)

    def limit(self, name, *, truncated=True):
        if name not in self.coverage["scope_limits"]:
            self.coverage["scope_limits"].append(name)
        if truncated:
            self.coverage["truncated"] = True

    def configure(self):
        config = self.source.config.get("discovery")
        if not isinstance(config, dict):
            raise CrawlError("config.discovery must be an object")
        self.max_pages = _positive_limit(config, "max_pages", 100, 1000)
        self.max_products = _positive_limit(config, "max_products", 500, 5000)
        self.coverage.update(max_pages=self.max_pages, max_products=self.max_products)
        bounded_refresh = config.get("bounded_refresh", False)
        if not isinstance(bounded_refresh, bool):
            raise CrawlError("bounded_refresh must be a boolean")
        self.coverage["bounded_refresh"] = bounded_refresh
        catalogs = config.get("catalogs", config.get("catalog_urls", []))
        sitemaps = config.get("sitemaps", [])
        catalog_sitemaps = config.get("catalog_sitemaps", [])
        if (
            not isinstance(catalogs, list)
            or not isinstance(sitemaps, list)
            or not isinstance(catalog_sitemaps, list)
            or not (catalogs or sitemaps or catalog_sitemaps)
        ):
            raise CrawlError("Discovery requires catalogs, sitemaps, or catalog_sitemaps")
        if config.get("respect_robots", True) is not True:
            raise CrawlError("Discovery requires robots.txt compliance")
        selector = config.get("product_selector")
        next_selector = config.get("next_selector")
        if (catalogs or catalog_sitemaps) and (
            not isinstance(selector, str) or not selector.strip()
        ):
            raise CrawlError("Catalog discovery requires an explicit product_selector")
        try:
            self.product_selector = soupsieve.compile(selector) if selector else None
            self.next_selector = soupsieve.compile(next_selector) if next_selector else None
        except (soupsieve.SelectorSyntaxError, TypeError) as exc:
            raise CrawlError(f"Invalid discovery CSS selector: {exc}") from exc
        self.patterns = _url_patterns(
            config, "product_url_patterns", config.get("product_url_pattern", [])
        )
        self.catalog_patterns = _url_patterns(config, "catalog_url_patterns")
        self.queryless = config.get("queryless", False)
        if not isinstance(self.queryless, bool):
            raise CrawlError("queryless must be a boolean")
        self.skip_disallowed_pagination = config.get("skip_disallowed_pagination", False)
        if not isinstance(self.skip_disallowed_pagination, bool):
            raise CrawlError("skip_disallowed_pagination must be a boolean")
        if sitemaps and not self.patterns:
            raise CrawlError("Sitemap discovery requires explicit product_url_patterns")
        if catalog_sitemaps and (not self.catalog_patterns or not self.patterns):
            raise CrawlError(
                "Catalog sitemap discovery requires explicit catalog and product URL patterns"
            )
        for kind, seeds in (
            ("catalog", catalogs),
            ("sitemap", sitemaps),
            ("catalog_sitemap", catalog_sitemaps),
        ):
            for seed in seeds:
                if isinstance(seed, str):
                    seed = {"url": seed}
                if not isinstance(seed, dict):
                    self.error("", "Discovery seed must be a URL or object")
                    continue
                overrides = {
                    key: deepcopy(value) for key, value in seed.items() if key in OVERRIDES
                }
                if "attributes" in overrides and not isinstance(overrides["attributes"], dict):
                    self.error(str(seed.get("url", "")), "Seed attributes must be an object")
                    continue
                self.enqueue(kind, seed.get("url"), overrides)

    def enqueue(self, kind, value, overrides, *, base=None, from_catalog_sitemap=False):
        try:
            url = _canonical(self.source, value, base)
            if kind == "catalog" and not _matches_patterns(url, self.catalog_patterns):
                raise CrawlError("Catalog URL is outside the configured category scope")
        except (CrawlError, ValueError) as exc:
            self.error(str(value or ""), exc)
            return
        if (
            kind == "catalog"
            and (self.skip_disallowed_pagination or from_catalog_sitemap)
            and self.policy is not None
            and not self.policy.allows(url)
        ):
            # An explicitly forbidden discovered catalog is a coverage boundary.
            if url not in self.blocked_catalogs:
                self.blocked_catalogs.add(url)
                self.coverage["robots_blocked"] += 1
                if from_catalog_sitemap:
                    self.coverage["robots_blocked_catalogs"] += 1
                    self.limit("robots_catalogs", truncated=False)
                else:
                    self.coverage["robots_blocked_pagination"] += 1
                    self.limit("robots_pagination", truncated=False)
            return
        key = (kind, url)
        if key in self.queued:
            self.coverage["duplicate_links"] += 1
            if self.queued[key] != overrides:
                self.error(url, "The same discovery page has conflicting seed overrides")
            return
        if len(self.queued) >= self.max_pages:
            self.limit("max_pages")
            return
        self.queued[key] = overrides
        self.queue.append((kind, url, overrides))

    def guard(self, url):
        canonical = _canonical(self.source, url)
        if self.queryless and urlsplit(canonical).query:
            raise CrawlError("Discovery scope does not allow query URLs")
        if self.policy is None:
            raise CrawlError("robots.txt policy is unavailable")
        if not self.policy.allows(canonical):
            self.coverage["robots_blocked"] += 1
            raise CrawlError("robots.txt disallows this URL")
        return canonical

    def product_guard(self, url):
        canonical = self.guard(url)
        if not _matches_patterns(canonical, self.patterns):
            raise CrawlError("Product URL is outside the configured product scope")
        return canonical

    def robots(self):
        parts = urlsplit(self.source.base_url)
        url = _canonical(
            self.source, urlunsplit((parts.scheme, parts.netloc, "/robots.txt", "", ""))
        )
        try:
            text = self.client.get(url, content_types=TEXT_TYPES)
        except Exception as exc:
            if getattr(exc, "status_code", None) in {404, 410}:
                self.policy = RobotsPolicy("")
                return True
            self.error(url, f"Unable to establish robots.txt policy: {exc}", kind="robots")
            return False
        self.policy = RobotsPolicy(text)
        return True

    def add_product(self, value, overrides, *, base):
        try:
            url = _canonical(self.source, value, base)
            if self.queryless and urlsplit(url).query:
                self.coverage["filtered_product_links"] = (
                    self.coverage.get("filtered_product_links", 0) + 1
                )
                return
            self.guard(url)
            if not _matches_patterns(url, self.patterns):
                self.coverage["filtered_product_links"] = (
                    self.coverage.get("filtered_product_links", 0) + 1
                )
                return
        except (CrawlError, ValueError) as exc:
            self.error(str(value or ""), exc)
            return
        if url in self.rejected_products:
            return
        entry = {"url": url, **deepcopy(overrides)}
        if url in self.products:
            self.coverage["duplicate_links"] += 1
            existing = self.products[url]
            merged = dict(existing)
            for key, value in entry.items():
                if key == "attributes":
                    value = {**existing.get(key, {}), **value}
                    conflict = any(
                        name in existing.get(key, {}) and existing[key][name] != item
                        for name, item in entry[key].items()
                    )
                else:
                    conflict = key in existing and existing[key] != value
                if conflict:
                    self.error(url, "Conflicting product metadata across discovery seeds")
                    self.rejected_products.add(url)
                    self.products.pop(url)
                    return
                merged[key] = value
            self.products[url] = merged
            return
        if len(self.products) >= self.max_products:
            self.limit("max_products")
            return
        self.products[url] = entry
        if len(self.products) == self.max_products:
            self.limit("max_products")

    def catalog(self, text, url, overrides):
        soup = BeautifulSoup(text, "html.parser")
        base_tag = soup.find("base", href=True)
        if base_tag:
            url = _canonical(self.source, base_tag["href"], url)
        nodes = self.product_selector.select(soup)
        if not nodes:
            self.error(url, "product_selector matched no product links", kind="selector")
        for node in nodes:
            link = node if node.has_attr("href") else node.select_one("a[href]")
            if link is None:
                self.error(url, "A product_selector match has no link", kind="selector")
                continue
            if self.source.config.get("phone_only"):
                from .phone_crawler import is_phone_title, is_product_listing_url

                # The legacy automatic selector includes /product-, which also
                # matches WooCommerce /product-category/ navigation. Exclude
                # taxonomy pages before they consume the bounded product quota.
                if is_product_listing_url(urljoin(url, link.get("href", ""))):
                    self.coverage["filtered_catalog_links"] = (
                        self.coverage.get("filtered_catalog_links", 0) + 1
                    )
                    continue

                label = node.get_text(" ", strip=True)
                if not label:
                    label = " ".join(image.get("alt", "") for image in node.select("img[alt]"))
                if not is_phone_title(label):
                    self.coverage["filtered_non_phone_links"] = (
                        self.coverage.get("filtered_non_phone_links", 0) + 1
                    )
                    continue
            self.add_product(link.get("href"), overrides, base=url)
            if len(self.products) >= self.max_products:
                break
        if self.next_selector:
            for node in self.next_selector.select(soup):
                link = node if node.has_attr("href") else node.select_one("a[href]")
                if link is None:
                    self.error(url, "A next_selector match has no link", kind="selector")
                    continue
                self.enqueue("catalog", link.get("href"), overrides, base=url)

    def sitemap(self, text, url, overrides, *, catalogs=False):
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
            raise CrawlError("DTD/entity declarations are forbidden in sitemaps")
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise CrawlError(f"Malformed sitemap XML: {exc}") from exc
        kind = root.tag.rsplit("}", 1)[-1]
        if kind not in {"urlset", "sitemapindex"}:
            raise CrawlError("Expected sitemap urlset or sitemapindex")
        for child in root:
            expected = "sitemap" if kind == "sitemapindex" else "url"
            if child.tag.rsplit("}", 1)[-1] != expected:
                continue
            location = next(
                (node.text for node in child if node.tag.rsplit("}", 1)[-1] == "loc"), None
            )
            if not location:
                self.error(url, "Sitemap entry is missing loc")
                continue
            if kind == "sitemapindex":
                self.enqueue(
                    "catalog_sitemap" if catalogs else "sitemap", location, overrides, base=url
                )
                continue
            try:
                candidate = _canonical(self.source, location, url)
            except (CrawlError, ValueError) as exc:
                self.error(location, exc)
                continue
            if catalogs:
                if (
                    _matches_patterns(candidate, self.catalog_patterns)
                    and not (self.queryless and urlsplit(candidate).query)
                ):
                    self.enqueue(
                        "catalog", candidate, overrides, base=url, from_catalog_sitemap=True
                    )
                else:
                    self.coverage["filtered_catalog_links"] = (
                        self.coverage.get("filtered_catalog_links", 0) + 1
                    )
            elif _matches_patterns(candidate, self.patterns):
                self.add_product(candidate, overrides, base=url)
                if len(self.products) >= self.max_products:
                    break

    def catalog_sitemap(self, text, url, overrides):
        self.sitemap(text, url, overrides, catalogs=True)

    def run(self):
        try:
            self.configure()
            if not self.queue or not self.robots():
                return self.result()
            while self.queue and self.coverage["pages_attempted"] < self.max_pages:
                if len(self.products) >= self.max_products:
                    self.limit("max_products")
                    break
                kind, url, overrides = self.queue.popleft()
                try:
                    self.guard(url)
                    self.coverage["pages_attempted"] += 1
                    if self.coverage["pages_attempted"] == self.max_pages:
                        self.limit("max_pages")
                    resolved = [url]

                    def request_guard(destination):
                        resolved[0] = self.guard(destination)
                        if kind == "catalog" and not _matches_patterns(
                            resolved[0], self.catalog_patterns
                        ):
                            raise CrawlError(
                                "Catalog redirect is outside the configured category scope"
                            )
                        return resolved[0]

                    text = self.client.get(
                        url,
                        content_types=HTML_TYPES if kind == "catalog" else XML_TYPES,
                        url_guard=request_guard,
                    )
                    self.coverage["pages_fetched"] += 1
                    self.coverage[kind + "_pages"] += 1
                    getattr(self, kind)(text, resolved[0], overrides)
                except Exception as exc:
                    self.error(url, exc, kind=kind)
        except Exception as exc:
            self.error("", exc, kind="configuration")
        return self.result()

    def result(self):
        if self.policy is not None and not self.products and not self.errors:
            self.error(
                self.source.base_url,
                "No product URLs selected within the configured scope",
                kind="coverage",
            )
        self.coverage["discovered_products"] = len(self.products)
        self.coverage["complete_within_configured_scope"] = bool(
            self.policy is not None
            and not self.errors
            and not self.coverage["truncated"]
            and not self.blocked_catalogs
            and not self.queue
        )
        return {
            "entries": list(self.products.values()),
            "errors": self.errors,
            "coverage": self.coverage,
            "url_guard": self.product_guard,
        }


def discover_product_urls(source, client):
    """Return entries/errors/coverage; no database writes or product-page fetching."""
    return _Discovery(source, client).run()
