"""Extensible crawlers; adapters return records and never mutate catalog models."""

import copy
import hashlib
import json
import re
from abc import ABC, abstractmethod
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup

from catalog.colors import normalize_color
from catalog.profiles import EXACT_FIELDS, normalize_text

from .approved_identity_mapping import approved_identity_claims
from .http import CrawlError, SafeHTTPClient, validate_source_url
from .identity_evidence import (
    PUBLIC_IDENTITY_SCOPE,
    SCHEMA_FIELDS,
    description_claims,
    labelled_text_rows,
    schema_claims,
    title_claims,
)
from .public_product_evidence import (
    bounded_property_rows,
    schema_description,
    selected_entity,
    selected_html_evidence,
    verified_watch_offer_options,
    watch_catalog_evidence,
)

_COLOR_LABELS = {"color", "colour", "colorway", "رنگ", "طرح رنگ نسخه"}


def _without_color_attributes(attributes):
    return {
        key: value for key, value in attributes.items() if normalize_text(key) not in _COLOR_LABELS
    }


def _color_observation(raw, source):
    text = normalize_text(raw) if isinstance(raw, str) else ""
    unspecified = {
        "*",
        "متنوع",
        "متغیر",
        "تصادفی",
        "انتخاب کنید",
        "هر رنگ",
        "تمام رنگ ها",
        "همه رنگها",
        "چند رنگ",
        "رنگ بندی",
        "various",
        "random",
        "multiple colors",
    }
    color = (
        normalize_color(raw)
        if text
        and text not in unspecified
        and not re.search(r"[,،;؛|]|(?:^|\s)(?:یا|or)(?:\s|$)", text)
        else ""
    )
    return {"source": source, "raw": raw, "normalized": color}


def _color_evidence(observations):
    colors = {entry["normalized"] for entry in observations if entry["normalized"]}
    status = "conflict" if len(colors) > 1 else "observed" if colors else "missing"
    return {
        "status": status,
        "value": next(iter(colors)) if status == "observed" else "",
        "observations": observations,
    }


def _remove_shared_color_confirmation(variants):
    """A reused image across distinct selected colors does not prove either color."""
    image_colors = {}
    for variant in variants:
        if image := variant.get("image_url"):
            image_colors.setdefault(image, set()).add(variant.get("color", ""))
    for variant in variants:
        if variant.get("_image_color_confirmed") and len(image_colors[variant["image_url"]]) > 1:
            variant.pop("_image_color_confirmed", None)
            variant["_image_evidence"]["status"] = "shared_across_colors"


class BaseStoreCrawler(ABC):
    parser_version = "1"

    def __init__(self, source):
        self.source = source
        self.errors = []
        self.coverage = {
            "scope": "unverified",
            "complete_within_configured_scope": False,
            "entire_store_catalog_verified": False,
        }
        if not isinstance(source.config, dict):
            raise CrawlError("Source config must be an object")

    @abstractmethod
    def records(self):
        """Yield independent records in the format documented in CONTRACT.md."""
        raise NotImplementedError


class InlineCrawler(BaseStoreCrawler):
    """Explicit import/demo data. No network, enrichment or matching is performed."""

    def records(self):
        records = self.source.config.get("records")
        if not isinstance(records, list):
            raise CrawlError("The inline/import adapter requires a config.records list")
        self.coverage.update(scope="configured_records", configured_records=len(records))
        for record in records:
            yield copy.deepcopy(record)
        self.coverage["complete_within_configured_scope"] = True


def _list(value):
    return value if isinstance(value, list) else [value] if value is not None else []


class JSONLDCrawler(BaseStoreCrawler):
    """Read Product/ProductGroup JSON-LD from explicitly configured product URLs.

    Unknown category/model/attributes are never guessed from an unrelated title.
    Map store property names with config.attribute_map; supply category and other
    known metadata with config.defaults or per-URL overrides.
    """

    parser_version = "jsonld-3"

    def fetched_entries(self, entries, client, url_guard):
        """Bounded prefetch; parsing and all database writes remain sequential."""

        def fetch(entry, http):
            url = entry["url"]
            html = http.get(url, url_guard=url_guard) if url_guard else http.get(url)
            return html, http.last_url or url

        concurrency = getattr(self, "fetch_concurrency", 1)
        if concurrency == 1:
            for entry in entries:
                yield entry, lambda entry=entry: fetch(entry, client)
            return
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            pending = deque()
            iterator = iter(entries)
            for entry in iterator:
                pending.append((entry, pool.submit(fetch, entry, SafeHTTPClient(self.source))))
                if len(pending) == concurrency:
                    first, future = pending.popleft()
                    yield first, future.result
            while pending:
                first, future = pending.popleft()
                yield first, future.result

    def records(self):
        config = self.source.config
        urls = config.get("urls", [])
        if not isinstance(urls, list) or len(urls) > 500:
            raise CrawlError("jsonld accepts at most 500 explicit config.urls")
        if not urls and "discovery" not in config:
            raise CrawlError("jsonld requires config.urls or config.discovery")
        defaults = config.get("defaults", {})
        mapping = config.get("attribute_map", {})
        if not isinstance(defaults, dict) or not isinstance(mapping, dict):
            raise CrawlError("defaults and attribute_map must be objects")
        if not isinstance(defaults.get("attributes", {}), dict):
            raise CrawlError("defaults.attributes must be an object")

        def merge_entry(existing, incoming):
            merged = {**existing}
            for key, value in incoming.items():
                if key == "attributes":
                    if not isinstance(value, dict) or not isinstance(merged.get(key, {}), dict):
                        raise CrawlError("URL attributes must be an object")
                    previous = merged.get(key, {})
                    if any(
                        name in previous and previous[name] != item for name, item in value.items()
                    ):
                        raise CrawlError("Conflicting product attributes for duplicate URL")
                    merged[key] = {**previous, **value}
                elif key in merged and merged[key] != value:
                    raise CrawlError("Conflicting metadata for duplicate configured URL")
                else:
                    merged[key] = value
            return merged

        client = SafeHTTPClient(self.source)
        # Reject unsafe origins before making any network requests.
        entries = {}
        for entry in urls:
            entry = {"url": entry} if isinstance(entry, str) else entry
            if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
                raise CrawlError("Every configured URL must be a URL string or object with url")
            validate_source_url(self.source, entry["url"], resolve=False)
            normalized = urldefrag(entry["url"])[0]
            entry = {**entry, "url": normalized}
            entries[normalized] = merge_entry(entries.get(normalized, {}), entry)
        self.coverage.update(
            scope="configured_urls",
            configured_urls=len(entries),
            fetched_product_pages=0,
            records_emitted=0,
            complete_within_configured_scope=True,
        )
        url_guard = getattr(self, "url_guard", None)
        respect_robots = config.get("respect_robots", False)
        if not isinstance(respect_robots, bool):
            raise CrawlError("respect_robots must be a boolean")
        if respect_robots and url_guard is None and "discovery" not in config:
            from .merchants import robots_client

            client, url_guard = robots_client(self.source)
        if "discovery" in config:
            from .discovery import discover_product_urls

            result = discover_product_urls(self.source, client)
            self.errors.extend(result["errors"])
            self.coverage.update(result["coverage"])
            self.coverage["scope"] = "configured_catalog_discovery"
            url_guard = result.get("url_guard")
            for entry in result["entries"]:
                normalized = urldefrag(entry["url"])[0]
                if normalized in entries:
                    try:
                        entries[normalized] = merge_entry(entries[normalized], entry)
                    except CrawlError as exc:
                        self.errors.append({"url": normalized, "error": str(exc)})
                        entries.pop(normalized)
                        continue
                else:
                    entries[normalized] = {**entry, "url": normalized}
            cap = result["coverage"].get("max_products", 500)
            if len(entries) > cap:
                self.coverage["truncated"] = True
                self.coverage["complete_within_configured_scope"] = False
                self.coverage.setdefault("scope_limits", []).append("combined_max_products")
                if not self.coverage.get("bounded_refresh"):
                    self.errors.append(
                        {
                            "error": "Combined explicit/discovered URLs exceed max_products",
                            "stage": "coverage",
                        }
                    )
                entries = dict(list(entries.items())[:cap])
        self.coverage["product_urls"] = len(entries)
        for entry, fetch in self.fetched_entries(entries.values(), client, url_guard):
            url = entry["url"]
            try:
                html, final_url = fetch()
                self.coverage["fetched_product_pages"] += 1
                metadata = {**defaults, **entry}
                if not isinstance(entry.get("attributes", {}), dict):
                    raise CrawlError("URL attributes must be an object")
                metadata["attributes"] = {
                    **defaults.get("attributes", {}),
                    **entry.get("attributes", {}),
                }
                for record in self.parse_html(html, final_url, metadata, mapping):
                    if config.get("phone_only"):
                        from .phone_crawler import is_phone_title

                        if not is_phone_title(record.get("title", "")):
                            continue
                    self.coverage["records_emitted"] += 1
                    yield record
            except (CrawlError, ValueError, TypeError, KeyError) as exc:
                self.errors.append({"url": url, "error": str(exc)})
        if self.errors:
            self.coverage["complete_within_configured_scope"] = False

    def parse_html(self, html, url, defaults=None, mapping=None):
        """Extract independent SKUs without inferring identity from price or position."""
        defaults = {} if defaults is None else defaults
        mapping = {} if mapping is None else mapping
        if not isinstance(defaults, dict) or not isinstance(mapping, dict):
            raise CrawlError("defaults and attribute_map must be objects")
        if not isinstance(defaults.get("attributes", {}), dict):
            raise CrawlError("defaults.attributes must be an object")
        if any(
            not isinstance(key, str) or not isinstance(value, str) for key, value in mapping.items()
        ):
            raise CrawlError("attribute_map keys and values must be strings")

        def problem(message, *, scope="product", product_id=None, variant_id=None):
            error = {"url": url, "stage": "parse", "scope": scope, "error": message}
            if product_id is not None:
                error["product_id"] = str(product_id)
            if variant_id is not None:
                error["variant_id"] = str(variant_id)
            self.errors.append(error)

        def identifier(value):
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                return str(value).strip()
            return ""

        def iri(value):
            value = identifier(value)
            return value if value.startswith("_:") else urljoin(url, value) if value else ""

        def node_key(node):
            if isinstance(node, str):
                return iri(node)
            return iri(node.get("@id")) or ("inline", id(node))

        def has_type(node, name):
            return isinstance(node, dict) and any(
                isinstance(value, str) and value.rsplit("/", 1)[-1].rsplit(":", 1)[-1] == name
                for value in _list(node.get("@type"))
            )

        def digest(value):
            return hashlib.sha256(
                json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
            ).hexdigest()[:24]

        def bounded(value):
            value = str(value)
            return value if len(value) <= 190 else value[:120] + "~" + digest(value)

        soup = BeautifulSoup(html, "html.parser")
        nodes = []
        for number, script in enumerate(soup.find_all("script"), 1):
            if (
                str(script.get("type", "")).lower().split(";", 1)[0].strip()
                != "application/ld+json"
            ):
                continue
            try:
                data = json.loads(script.string or script.get_text())
            except (json.JSONDecodeError, TypeError, RecursionError):
                problem(f"Malformed JSON-LD block {number}", scope="jsonld_block")
                continue
            pending = [(data, 0)]
            while pending:
                value, depth = pending.pop()
                if depth > 80:
                    problem("JSON-LD nesting limit exceeded", scope="jsonld_block")
                    continue
                if isinstance(value, list):
                    pending.extend((item, depth + 1) for item in reversed(value))
                elif isinstance(value, dict):
                    if len(nodes) >= 20000:
                        problem("JSON-LD node limit exceeded", scope="jsonld_block")
                        pending.clear()
                        break
                    nodes.append(value)
                    # Breadcrumb labels are navigation text, not definitions of
                    # the commerce entities whose URLs they reuse.
                    ignored_keys = (
                        {"@context", "itemListElement"}
                        if has_type(value, "BreadcrumbList")
                        else {"@context"}
                    )
                    pending.extend(
                        (item, depth + 1)
                        for key, item in reversed(list(value.items()))
                        if key not in ignored_keys and isinstance(item, (dict, list))
                    )

        index = {}
        conflicting_ids = set()
        description_conflicts = set()
        identity_fields = set(SCHEMA_FIELDS) | set().union(*EXACT_FIELDS.values())
        for node in nodes:
            key = iri(node.get("@id"))
            if not key:
                continue
            previous = index.get(key, {})
            critical = (
                "sku",
                "mpn",
                "model",
                "brand",
                "productGroupID",
                "price",
                "priceCurrency",
                "itemCondition",
                "color",
                "name",
                "value",
                "@value",
                "unitText",
                "unitCode",
                "propertyID",
                *identity_fields,
            )
            if any(
                field in previous and field in node and previous[field] != node[field]
                for field in critical
            ):
                if key not in conflicting_ids:
                    problem(
                        "Conflicting definitions for one JSON-LD @id",
                        scope="reference",
                        variant_id=key,
                    )
                conflicting_ids.add(key)
            if (
                "description" in previous
                and "description" in node
                and previous["description"] != node["description"]
            ):
                description_conflicts.add(key)
            merged = {**previous, **node}
            for field in ("hasVariant", "offers", "additionalProperty"):
                if field in previous and field in node and previous[field] != node[field]:
                    merged[field] = _list(previous[field]) + [
                        item for item in _list(node[field]) if item not in _list(previous[field])
                    ]
            index[key] = merged

        def deref(value):
            if isinstance(value, str) and iri(value) in index:
                value = {"@id": value}
            if not isinstance(value, dict):
                return value
            key = iri(value.get("@id"))
            if key in conflicting_ids:
                raise CrawlError("Ambiguous JSON-LD reference")
            return index[key] if key in index else value

        def resolved(value, label):
            result = deref(value)
            if not isinstance(result, dict) or not any(
                key not in {"@id", "@type", "@context"} for key in result
            ):
                raise CrawlError(f"Unresolved or invalid {label}")
            return result

        def text_value(value):
            value = deref(value)
            if isinstance(value, dict):
                value = value.get("name", value.get("value", value.get("@value", "")))
            return identifier(value)

        def url_value(value):
            if isinstance(value, dict):
                value = value.get("url") or value.get("@id")
            return identifier(value)

        def brand_value(node):
            brands = _list(node.get("brand"))
            return text_value(brands[0]) if len(brands) == 1 else ""

        def own_image(node):
            image = deref(next(iter(_list(node.get("image"))), ""))
            if isinstance(image, dict):
                image = image.get("url") or image.get("contentUrl") or ""
            image = identifier(image)
            return urljoin(url, image) if image else ""

        def selected_color_observations(node, rows, scope):
            observations = []
            if "color" in node:
                raw = node["color"]
                # An explicit named color object is allowed, but a list of
                # choices cannot establish which color belongs to an offer.
                value = text_value(raw) if isinstance(raw, (str, dict)) else raw
                observations.append(_color_observation(value, f"{scope}.color"))
            for row in rows:
                if normalize_text(row["label"]) in _COLOR_LABELS:
                    observations.append(_color_observation(row["value"], row["source"]))
            return observations

        def property_value(raw, container=None):
            value = deref(raw)
            unit_container = container or {}
            unit_sources = [unit_container]
            if isinstance(value, dict) and ("value" in value or "@value" in value):
                unit_sources.append(value)
                unit_container = {**unit_container, **value}
                value = value.get("value", value.get("@value"))
            unit = unit_container.get("unitText") or unit_container.get("unitCode")
            # UNECE Recommendation 20 supplies explicit gigabyte/terabyte codes.
            known_units = {
                "e34": "gb",
                "gb": "gb",
                "gigabyte": "gb",
                "gigabytes": "gb",
                "گیگابایت": "gb",
                "e35": "tb",
                "tb": "tb",
                "terabyte": "tb",
                "terabytes": "tb",
                "ترابایت": "tb",
                "mb": "mb",
                "megabyte": "mb",
                "megabytes": "mb",
                "مگابایت": "mb",
            }
            observed_units = {
                known_units[normalize_text(observed)]
                for source in unit_sources
                for observed in (source.get("unitText"), source.get("unitCode"))
                if normalize_text(observed) in known_units
            }
            if len(observed_units) > 1:
                raise CrawlError("Conflicting units in JSON-LD property")
            if unit:
                unit = {"e34": "GB", "e35": "TB"}.get(normalize_text(unit), unit)
            if unit and type(value) in (str, int, float):
                return f"{value} {unit}"
            return value

        def selected_schema(node):
            return {
                **node,
                **{key: property_value(node[key]) for key in identity_fields if key in node},
            }

        def property_rows(node, scope):
            rows = []
            for number, raw in enumerate(_list(node.get("additionalProperty"))):
                prop = deref(raw)
                if not isinstance(prop, dict):
                    raise CrawlError("Invalid additionalProperty")
                name = text_value(prop.get("name") or prop.get("propertyID"))
                if not name or prop.get("value") is None:
                    continue
                rows.append(
                    {
                        "label": mapping.get(name, name),
                        "raw_label": name,
                        "value": property_value(prop["value"], prop),
                        "source": f"{scope}.additionalProperty[{number}]",
                    }
                )
            for schema_key, attribute in mapping.items():
                if node.get(schema_key) is not None:
                    rows.append(
                        {
                            "label": attribute,
                            "raw_label": schema_key,
                            "value": property_value(node[schema_key]),
                            "source": f"{scope}.{schema_key}",
                        }
                    )
            return rows

        def properties(node):
            attrs = {}
            for row in property_rows(node, "schema.product"):
                key, value = row["label"], row["value"]
                if (
                    key in attrs
                    and attrs[key] != value
                    and ".additionalProperty[" in row["source"]
                    and normalize_text(key) not in _COLOR_LABELS
                ):
                    raise CrawlError(f"Conflicting additionalProperty: {key}")
                attrs[key] = value
            return attrs

        def metadata(node, parent):
            attrs = {**parent.get("attributes", {}), **properties(node)}
            explicit_model = text_value(node.get("model"))
            mpn = text_value(node.get("mpn"))
            if explicit_model:
                model_evidence = {"kind": "schema_model", "value": explicit_model}
            elif mpn:
                model_evidence = {"kind": "mpn", "value": mpn}
            else:
                model_evidence = parent.get("_model_evidence") or {
                    "kind": "configured" if parent.get("model") else "missing",
                    "value": parent.get("model", ""),
                }
            image = own_image(node)
            return {
                "title": text_value(node.get("name")) or parent.get("title", ""),
                "category": defaults.get("category")
                or text_value(node.get("category"))
                or parent.get("category", ""),
                "brand": brand_value(node) or parent.get("brand", ""),
                "model": explicit_model or mpn or parent.get("model", ""),
                "_model_evidence": model_evidence,
                "attributes": attrs,
                "image_url": image or parent.get("image_url", ""),
                "color": text_value(node.get("color")) or parent.get("color", ""),
                "registration": text_value(node.get("registration")) or parent.get("registration"),
            }

        products = []
        seen_products = set()
        for node in nodes:
            if not (has_type(node, "Product") or has_type(node, "ProductGroup")):
                continue
            key = node_key(node)
            if key not in seen_products:
                seen_products.add(key)
                products.append(node)
        if not products:
            raise CrawlError("No Product or ProductGroup JSON-LD found")

        reverse_children = {}
        child_keys = set()
        for node in products:
            node = index.get(node_key(node), node)
            for child in _list(node.get("hasVariant")):
                if isinstance(child, (dict, str)):
                    child_keys.add(node_key(child))
            for parent in _list(node.get("isVariantOf")):
                if isinstance(parent, (dict, str)):
                    reverse_children.setdefault(node_key(parent), []).append(node)
                    child_keys.add(node_key(node))
        primary_roots = [node for node in products if node_key(node) not in child_keys]
        # Visit disconnected cyclic components as well, but never emit an embedded
        # SKU a second time just because it also appears in the graph index.
        roots = primary_roots + sorted(
            products, key=lambda node: not has_type(node, "ProductGroup")
        )
        traversed = set()

        def leaves(node, parent, active, product_id):
            key = node_key(node)
            traversed.add(key)
            if key in active or len(active) >= 64:
                problem(
                    "Cyclic or excessively nested hasVariant",
                    scope="variant",
                    product_id=product_id,
                )
                return
            try:
                node = resolved(node, "ProductGroup.hasVariant")
                meta = metadata(node, parent)
            except (CrawlError, ValueError, TypeError) as exc:
                problem(str(exc), scope="variant", product_id=product_id)
                return
            children = _list(node.get("hasVariant")) + reverse_children.get(key, [])
            if not children:
                yield node, meta
                return
            emitted = set()
            for child in children:
                if not isinstance(child, (dict, str)):
                    problem(
                        "Invalid ProductGroup.hasVariant", scope="variant", product_id=product_id
                    )
                    continue
                child_key = node_key(child)
                if child_key in emitted:
                    continue
                emitted.add(child_key)
                yield from leaves(child, meta, active | {key}, product_id)

        def offers_from(raw, active=None):
            active = set() if active is None else active
            for item in _list(raw):
                offer = resolved(item, "Offer")
                key = node_key(item)
                if key in active or len(active) >= 32:
                    raise CrawlError("Cyclic AggregateOffer")
                if has_type(offer, "AggregateOffer"):
                    if offer.get("offers"):
                        yield from offers_from(offer["offers"], active | {key})
                    # A range boundary is not a cash offer.
                else:
                    yield offer

        def warranty_text(offer):
            value = deref(offer.get("warranty"))
            if isinstance(value, dict):
                label = text_value(value.get("name") or value.get("description"))
                duration = deref(value.get("durationOfWarranty"))
                if not label and isinstance(duration, dict) and duration.get("value") is not None:
                    label = f"{duration['value']} {duration.get('unitText') or duration.get('unitCode') or ''}".strip()
                return label or text_value(value.get("warrantyScope"))
            return text_value(value)

        def kind_of(offer, spec):
            terms = " ".join(
                str(value or "")
                for value in (
                    offer.get("name"),
                    offer.get("priceType"),
                    spec.get("name"),
                    spec.get("@type"),
                    spec.get("priceType"),
                )
            ).lower()
            if (
                any(
                    term in terms
                    for term in (
                        "installment",
                        "instalment",
                        "subscription",
                        "monthly",
                        "اقساط",
                        "قسط",
                    )
                )
                or spec.get("billingDuration")
                or offer.get("billingDuration")
            ):
                return "installment"
            if any(
                term in terms for term in ("strikethrough", "listprice", "msrp", "aggregateoffer")
            ):
                return "unknown"
            return "cash"

        records_by_id = {}
        ambiguous_products = set()
        for raw_product in roots:
            if node_key(raw_product) in traversed:
                continue
            traversed.add(node_key(raw_product))
            product_id = identifier(raw_product.get("sku") or raw_product.get("@id")) or url
            try:
                product = resolved(raw_product, "Product")
                product_url = urljoin(url, url_value(product.get("url")) or url)
                if any(char.isspace() for char in product_url) or re.search(
                    r"%(?![0-9a-fA-F]{2})", product_url
                ):
                    # Some merchant SEO plugins concatenate the page title into
                    # Product.url. Use the fetched URL and retain the raw schema.
                    supplied, fetched = urlsplit(product_url), urlsplit(url)
                    if (supplied.scheme, supplied.netloc) != (fetched.scheme, fetched.netloc):
                        raise CrawlError("Malformed product URL")
                    product_url = url
                product_id = (
                    identifier(product.get("productGroupID"))
                    or identifier(product.get("sku"))
                    or iri(product.get("@id"))
                    or product_url
                )
                configured_id = identifier(defaults.get("external_id"))
                if configured_id:
                    product_id = configured_id + ":" + product_id
                initial = {
                    **defaults,
                    "title": defaults.get("title", ""),
                    "attributes": dict(defaults.get("attributes", {})),
                }
                meta = metadata(product, initial)
                record = {
                    "external_id": bounded(product_id),
                    "url": product_url,
                    "title": meta["title"],
                    "category": meta["category"],
                    "brand": meta["brand"],
                    "model": meta["model"],
                    "attributes": _without_color_attributes(meta["attributes"]),
                    "image_url": meta["image_url"],
                    "variants": [],
                    "_jsonld": product,
                    "_model_evidence": meta["_model_evidence"],
                    "_parser_version": JSONLDCrawler.parser_version,
                    "_identity_source_scope": PUBLIC_IDENTITY_SCOPE,
                }
                leaf_nodes = list(leaves(product, initial, set(), product_id))
                prepared_leaves = []
                leaf_identities = {}
                ambiguous_children = set()
                for child, child_meta in leaf_nodes:
                    child_id = identifier(child.get("sku")) or iri(child.get("@id"))
                    technical = {
                        key: child_meta[key] for key in ("category", "brand", "model", "attributes")
                    }
                    if not child_id:
                        if node_key(child) == node_key(product) and len(leaf_nodes) == 1:
                            child_id = identifier(child.get("mpn")) or "default"
                        else:
                            discriminator = {
                                **technical,
                                "url": url_value(child.get("url")),
                                "color": child_meta["color"],
                                "mpn": text_value(child.get("mpn")),
                            }
                            child_id = "variant:" + digest(discriminator)
                    if child_id in leaf_identities and leaf_identities[child_id] != technical:
                        ambiguous_children.add(child_id)
                        problem(
                            "Conflicting technical identities share one SKU",
                            scope="variant",
                            product_id=product_id,
                            variant_id=child_id,
                        )
                    leaf_identities[child_id] = technical
                    prepared_leaves.append((child_id, child, child_meta))
                variants = {}
                ambiguous_offers = set()
                for child_id, child, child_meta in prepared_leaves:
                    if child_id in ambiguous_children:
                        continue
                    try:
                        product_rows = bounded_property_rows(property_rows(child, "schema.product"))
                        selected_text = []
                        unresolved = False
                        # Visible page specifications/description belong to the
                        # direct product only; a ProductGroup or multiple schema
                        # products cannot establish which offered SKU they describe.
                        if (
                            len(products) == len(leaf_nodes) == 1
                            and node_key(child) == node_key(product)
                            and not has_type(child, "ProductGroup")
                        ):
                            html_rows, html_text, unresolved = selected_html_evidence(
                                soup,
                                sku=identifier(child.get("sku")),
                                title=text_value(child.get("name")),
                            )
                            watch_layout = self.source.config.get("watch_spec_layout")
                            if child_meta["category"] == "watch" and watch_layout:
                                watch_rows = watch_catalog_evidence(
                                    soup, text_value(child.get("name")), watch_layout
                                )
                                if watch_rows and unresolved and watch_layout == "shopfa":
                                    unresolved = not verified_watch_offer_options(
                                        soup, child, text_value(child.get("name"))
                                    )
                                if watch_rows and not unresolved:
                                    html_rows += watch_rows
                            for row in html_rows:
                                row["raw_label"] = row["label"]
                                row["label"] = mapping.get(row["label"], row["label"])
                            product_rows = bounded_property_rows(product_rows + html_rows)
                            if not unresolved:
                                selected_text = (
                                    []
                                    if iri(child.get("@id")) in description_conflicts
                                    else schema_description(child.get("description"))
                                ) + html_text
                        entity = selected_entity(
                            brand_value(child),
                            text_value(child.get("model")),
                            text_value(child.get("name")),
                            product_rows,
                        )
                        if unresolved:
                            entity["unresolved_options"] = True
                        if (
                            child_meta["category"] == "watch"
                            and self.source.config.get("watch_spec_layout")
                            and not unresolved and product_rows
                            and not entity.get("model") and not entity.get("unresolved_options")
                        ):
                            # Explicit model label in the selected title; an alternate
                            # name is also retailer-provided, not inferred from a SKU.
                            watch_title = normalize_text(text_value(child.get("name")))
                            model_label = re.search(r"(?<!\w)مدل\s+(.+)$", watch_title)
                            alternate = text_value(child.get("alternateName"))
                            value = model_label[1] if model_label else normalize_text(alternate)
                            if value and len(value) <= 150 and not re.search(r"(?:\sیا\s|\sor\s|[,،;؛|])", value):
                                entity["model"] = value
                                entity["model_source"] = "schema.product.name" if model_label else "schema.product.alternateName"
                        if entity["brand"]:
                            child_meta["brand"] = entity["brand"]
                        if entity["model"]:
                            child_meta["model"] = entity["model"]
                            if not text_value(child.get("model")):
                                child_meta["_model_evidence"] = {
                                    "kind": "selected_property",
                                    "value": entity["model"],
                                    "source": entity["model_source"],
                                }
                        if len(leaf_nodes) == 1 and node_key(child) == node_key(product):
                            for key in ("brand", "model", "_model_evidence"):
                                record[key] = child_meta[key]
                        product_facts = (
                            []
                            if has_type(child, "ProductGroup")
                            else schema_claims(
                                selected_schema(child),
                                "schema.product",
                                category=child_meta["category"],
                                properties=product_rows,
                            )
                            + title_claims(
                                child_meta["category"],
                                text_value(child.get("name")),
                                "schema.product.name",
                            )
                        )
                        for excerpt in selected_text:
                            product_facts += description_claims(
                                child_meta["category"], excerpt["text"], excerpt["source"]
                            )
                        expanded = []
                        for raw_offer in _list(child.get("offers")):
                            try:
                                expanded.extend(offers_from(raw_offer))
                            except (CrawlError, ValueError, TypeError) as exc:
                                problem(
                                    str(exc),
                                    scope="offer",
                                    product_id=product_id,
                                    variant_id=child_id,
                                )
                        mapped_product_facts = (
                            approved_identity_claims(
                                child_meta["category"],
                                product_rows
                                + [
                                    row
                                    for excerpt in selected_text
                                    for row in labelled_text_rows(
                                        excerpt["text"], excerpt["source"]
                                    )
                                ],
                                self.source.config,
                                "schema.product",
                            )
                            if not has_type(child, "ProductGroup")
                            and not unresolved
                            and len(expanded) <= 1
                            else []
                        )
                        for offer in expanded or [{}]:
                            offer_rows = bounded_property_rows(property_rows(offer, "schema.offer"))
                            mapped_offer_facts = (
                                approved_identity_claims(
                                    child_meta["category"],
                                    offer_rows,
                                    self.source.config,
                                    "schema.offer",
                                )
                                if not has_type(child, "ProductGroup") and not unresolved
                                else []
                            )
                            # A parent's color or the configured default can
                            # describe a hero/default option rather than this
                            # SKU. Only observations at the selected leaf or
                            # offer establish the color of its sellable row.
                            product_colors = (
                                []
                                if has_type(child, "ProductGroup") or unresolved
                                else selected_color_observations(
                                    child,
                                    product_rows
                                    + [
                                        row
                                        for excerpt in selected_text
                                        for row in labelled_text_rows(
                                            excerpt["text"], excerpt["source"]
                                        )
                                    ],
                                    "schema.product",
                                )
                            )
                            offer_colors = selected_color_observations(
                                offer, offer_rows, "schema.offer"
                            )
                            for observations, facts in (
                                (product_colors, mapped_product_facts),
                                (offer_colors, mapped_offer_facts),
                            ):
                                observations.extend(
                                    {
                                        **_color_observation(claim["raw"], claim["source"]),
                                        "approved_mapping": claim["approved_mapping"],
                                        "raw_label": claim["raw_label"],
                                    }
                                    for claim in facts
                                    if claim["field"] == "colorway"
                                )
                            color_evidence = _color_evidence(product_colors + offer_colors)
                            color = color_evidence["value"]
                            offer_image = own_image(offer)
                            product_image = own_image(child)
                            image = offer_image or child_meta["image_url"]
                            image_source = "schema.offer.image" if offer_image else "fallback"
                            if (
                                not offer_image
                                and product_image
                                and color
                                and _color_evidence(product_colors)["value"] == color
                            ):
                                image_source = "schema.product.image"
                            image_confirmed = bool(color and image and image_source != "fallback")
                            specs = []
                            for raw_spec in _list(offer.get("priceSpecification")):
                                try:
                                    spec = resolved(raw_spec, "priceSpecification")
                                    if (
                                        spec.get("price") is not None
                                        or offer.get("price") is not None
                                    ):
                                        specs.append(spec)
                                except (CrawlError, ValueError, TypeError) as exc:
                                    problem(
                                        str(exc),
                                        scope="offer",
                                        product_id=product_id,
                                        variant_id=child_id,
                                    )
                            if offer.get("price") is not None:
                                # A direct price wins over a list-price specification,
                                # but explicit installment terms still apply to it.
                                specs = [
                                    next(
                                        (
                                            spec
                                            for spec in specs
                                            if kind_of(offer, spec) == "installment"
                                        ),
                                        {},
                                    )
                                ]
                            else:
                                specs = specs or [{}]
                            for spec in specs:
                                kind = kind_of(offer, spec)
                                legacy_color = text_value(offer.get("color")) or child_meta["color"]
                                if (
                                    color
                                    and offer_colors
                                    and normalize_color(legacy_color) != color
                                ):
                                    # The offer carries its own property, so a
                                    # shared parent/default label cannot make
                                    # different anonymous offers collide.
                                    legacy_color = color
                                condition = (
                                    text_value(
                                        offer.get("itemCondition") or child.get("itemCondition")
                                    )
                                    or "unknown"
                                )
                                warranty = warranty_text(offer)
                                seller = deref(offer.get("seller"))
                                seller_id = (
                                    (
                                        iri(seller.get("@id"))
                                        or text_value(seller.get("identifier"))
                                        or text_value(seller)
                                    )
                                    if isinstance(seller, dict)
                                    else text_value(seller)
                                )
                                terms = {
                                    "name": text_value(offer.get("name")),
                                    "url": text_value(offer.get("url")),
                                    "seller": seller_id,
                                    "condition": condition,
                                    # Keep the historic anonymous-offer digest
                                    # stable when color was already encoded. A
                                    # selected property can disambiguate offers
                                    # that previously shared an anonymous id.
                                    "color": legacy_color or color,
                                    "warranty": warranty,
                                    "kind": kind,
                                    "registration": text_value(offer.get("registration"))
                                    or child_meta.get("registration"),
                                    "spec_name": text_value(spec.get("name")),
                                    "spec_type": spec.get("@type"),
                                    "price_type": spec.get("priceType"),
                                    "billing_duration": spec.get("billingDuration"),
                                    "reference_quantity": spec.get("referenceQuantity"),
                                }
                                offer_id = iri(offer.get("@id")) or text_value(
                                    offer.get("identifier")
                                )
                                if not offer_id and offer:
                                    offer_id = (
                                        text_value(offer.get("sku")) + ":"
                                        if offer.get("sku")
                                        else "offer:"
                                    ) + digest(terms)
                                if spec:
                                    spec_id = (
                                        iri(spec.get("@id"))
                                        or text_value(spec.get("identifier"))
                                        or digest(terms)
                                    )
                                    offer_id = offer_id + ":price:" + spec_id
                                variant_id = bounded(
                                    child_id
                                    + ("~" + digest([child_id, offer_id]) if offer_id else "")
                                )
                                variant = {
                                    "external_id": variant_id,
                                    "title": child_meta["title"] or record["title"],
                                    "category": child_meta["category"],
                                    "brand": child_meta["brand"],
                                    "model": child_meta["model"],
                                    "_model_evidence": child_meta["_model_evidence"],
                                    "attributes": _without_color_attributes(
                                        child_meta["attributes"]
                                    ),
                                    "image_url": image,
                                    "color": color,
                                    "_color_evidence": color_evidence,
                                    "_image_evidence": {"source": image_source, "url": image},
                                    "warranty": warranty,
                                    "condition": condition,
                                    "registration": terms["registration"],
                                    "availability": text_value(offer.get("availability"))
                                    or "unknown",
                                    "price": offer.get("price")
                                    if offer.get("price") is not None
                                    else spec.get("price"),
                                    "currency": offer.get("priceCurrency")
                                    or spec.get("priceCurrency")
                                    or defaults.get("currency"),
                                    "price_kind": kind,
                                }
                                selected_facts = (
                                    product_facts
                                    + (
                                        []
                                        if has_type(child, "ProductGroup")
                                        else schema_claims(
                                            selected_schema(offer),
                                            "schema.offer",
                                            category=child_meta["category"],
                                            properties=offer_rows,
                                        )
                                    )
                                    + mapped_product_facts
                                    + mapped_offer_facts
                                )
                                if child_meta["category"] == "clothing":
                                    selected_facts = [
                                        claim
                                        for claim in selected_facts
                                        if claim["field"] != "colorway"
                                    ] + [
                                        {
                                            "field": "colorway",
                                            "raw": claim["raw"],
                                            "source": claim["source"],
                                            "value": claim["normalized"],
                                            **{
                                                key: claim[key]
                                                for key in ("approved_mapping", "raw_label")
                                                if key in claim
                                            },
                                        }
                                        for claim in color_evidence["observations"]
                                        if claim["normalized"]
                                    ]
                                if image_confirmed:
                                    variant["_image_color_confirmed"] = True
                                if selected_facts:
                                    variant["_selected_identity"] = selected_facts
                                if not has_type(child, "ProductGroup"):
                                    variant["_selected_entity"] = entity
                                    if product_rows or offer_rows:
                                        variant["_selected_properties"] = product_rows + offer_rows
                                    if selected_text:
                                        variant["_selected_text"] = selected_text
                                if variant_id in variants and variants[variant_id] != variant:
                                    if variant_id not in ambiguous_offers:
                                        problem(
                                            "Offers have no distinct stable identifiers or conditions",
                                            scope="offer",
                                            product_id=product_id,
                                            variant_id=variant_id,
                                        )
                                    ambiguous_offers.add(variant_id)
                                else:
                                    variants[variant_id] = variant
                    except (CrawlError, ValueError, TypeError, KeyError) as exc:
                        problem(
                            str(exc), scope="variant", product_id=product_id, variant_id=child_id
                        )
                record["variants"] = [
                    value for key, value in variants.items() if key not in ambiguous_offers
                ]
                _remove_shared_color_confirmation(record["variants"])
                if record["variants"]:
                    page_id = record["external_id"]
                    if page_id in records_by_id and records_by_id[page_id] != record:
                        if page_id not in ambiguous_products:
                            problem(
                                "Products have no distinct stable page identifiers",
                                product_id=page_id,
                            )
                        ambiguous_products.add(page_id)
                    else:
                        records_by_id[page_id] = record
                else:
                    problem(
                        "Product contains no unambiguous usable variants", product_id=product_id
                    )
            except (CrawlError, ValueError, TypeError, KeyError) as exc:
                problem(str(exc), product_id=product_id)

        published = [
            record for page_id, record in records_by_id.items() if page_id not in ambiguous_products
        ]
        _remove_shared_color_confirmation(
            [variant for record in published for variant in record["variants"]]
        )
        yield from published


class CrawlerRegistry:
    _crawlers = {"inline": InlineCrawler, "import": InlineCrawler, "jsonld": JSONLDCrawler}

    @classmethod
    def register(cls, name, crawler_class):
        if not issubclass(crawler_class, BaseStoreCrawler):
            raise TypeError("Crawler must inherit BaseStoreCrawler")
        if name in cls._crawlers:
            raise ValueError(f"Crawler already registered: {name}")
        cls._crawlers[name] = crawler_class

    @classmethod
    def get(cls, name):
        try:
            return cls._crawlers[name]
        except KeyError as exc:
            raise CrawlError(f"Unknown source adapter: {name}") from exc

    @classmethod
    def names(cls):
        return tuple(sorted(cls._crawlers))
