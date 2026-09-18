"""Conservative claims from a retailer page; absence is never a positive fact."""

import json
import re
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from catalog.profiles import normalize_text

from .http import CrawlError


def _text(value):
    return normalize_text(BeautifulSoup(str(value or ""), "html.parser").get_text(" ", strip=True))


NEGATION = re.compile(
    r"\b(?:no|not|without|non|never|optional|excluding|unavailable)\b|"
    r"(?<!\w)(?:بدون|فاقد|عدم|ندارد|نیست|غیر|اختیاری)(?!\w)"
)


def stock_claim(value):
    if isinstance(value, bool) or value is None:
        return "unknown"
    try:
        count = Decimal(str(value))
    except InvalidOperation:
        return "unknown"
    if not count.is_finite() or count < 0 or count != count.to_integral_value():
        return "unknown"
    return "in_stock" if count > 0 else "out_of_stock"


def condition_claim(value):
    token = normalize_text(value)
    if token.startswith(("https://schema.org/", "http://schema.org/")):
        token = token.rsplit("/", 1)[-1]
    return {
        "new": "new",
        "newcondition": "new",
        "نو": "new",
        "used": "used",
        "usedcondition": "used",
        "کارکرده": "used",
        "refurbished": "refurbished",
        "refurbishedcondition": "refurbished",
        "open_box": "open_box",
        "open box": "open_box",
        "جعبه باز": "open_box",
    }.get(token, "")


def _product_nodes(soup):
    def collect(value):
        if isinstance(value, list):
            for item in value:
                yield from collect(item)
        elif isinstance(value, dict):
            types = value.get("@type") or value.get("type")
            if types == "Product" or isinstance(types, list) and "Product" in types:
                yield value
            yield from collect(value.get("@graph"))

    for script in soup.select('script[type="application/ld+json"]'):
        try:
            value = json.loads(script.string or script.get_text())
        except ValueError:
            continue
        yield from collect(value)


def product_schema(soup, sku):
    """Only a uniquely identified Product, never an unrelated recommendation."""
    if sku is None or not str(sku).strip():
        return {}
    matches = [value for value in _product_nodes(soup) if str(value.get("sku", "")) == str(sku)]
    return matches[0] if len(matches) == 1 else {}


def choose_farnaa_product(soup, url):
    """Select observed product identity; never combine metadata from separate nodes.

    Farnaa also emits a summary Product lacking identity and a detailed Product
    with an ``id`` URL. Its catalog SKU need not equal its numeric URL identifier.
    An unrelated SKU is therefore not a contradiction, but an explicit URL for
    another product is. Ambiguous pages are rejected rather than guessed.
    """
    target = urlsplit(url)
    target_path = target.path.rstrip("/")
    number = re.match(r"^/product/(\d+)(?:/|$)", target.path)
    if number is None:
        raise CrawlError("Farnaa product URL lacks an identifier")
    products = list(_product_nodes(soup))
    matches, compatible = [], []
    for product in products:
        exact = False
        contradiction = False
        for key in ("url", "id", "@id"):
            raw = product.get(key)
            if not isinstance(raw, str) or not raw:
                continue
            observed = urlsplit(urljoin(url, raw))
            observed_number = re.match(r"^/product/(\d+)(?:/|$)", observed.path)
            if observed.netloc.lower() != target.netloc.lower():
                contradiction = True
            elif observed.path.rstrip("/") == target_path:
                exact = True
            elif observed_number is None or observed_number[1] != number[1]:
                contradiction = True
        if contradiction:
            continue
        compatible.append(product)
        if exact or str(product.get("sku", "")) == number[1]:
            matches.append(product)
    if len(matches) == 1:
        return matches[0]
    if not matches and len(products) == len(compatible) == 1:
        return compatible[0]
    raise CrawlError("Farnaa product schema identity is missing, conflicting, or ambiguous")


def offer_conditions(variants, product, title):
    """Attach only explicitly scoped conditions, retaining the evidence per offer.

    Product-level itemCondition applies to the product. An Offer condition needs
    a stable offer ID, or a unique state/schema price and seller correspondence.
    One cheapest seller's JSON-LD must not label every marketplace offer new.
    """
    offers = []

    def collect(value, path):
        if isinstance(value, list):
            for index, child in enumerate(value):
                collect(child, f"{path}[{index}]")
        elif isinstance(value, dict):
            if value.get("offers"):
                collect(value["offers"], path + ".offers")
            elif (value.get("@type") or value.get("type")) != "AggregateOffer":
                # Count unconditioned siblings too: one conditioned offer does
                # not establish that a marketplace has only a single seller.
                offers.append((value, path))

    collect(product.get("offers"), "jsonld.offers")

    def same_amount(left, right):
        try:
            left, right = Decimal(str(left)), Decimal(str(right))
            return left.is_finite() and right.is_finite() and left > 0 and left == right
        except InvalidOperation:
            return False

    def matches(variant, claim):
        seller = claim.get("seller")
        name = seller.get("name", "") if isinstance(seller, dict) else seller or ""
        actual = variant.get("marketplace_seller")
        if isinstance(actual, dict):
            actual = actual.get("name", "")
        if actual and name and normalize_text(actual) != normalize_text(name):
            return False
        identifiers = {
            str(claim[key])
            for key in ("sku", "identifier", "@id")
            if isinstance(claim.get(key), (str, int)) and not isinstance(claim[key], bool)
        }
        if str(variant.get("external_id", "")) in identifiers - {""}:
            return True
        if not same_amount(variant.get("price"), claim.get("price")):
            return False
        if actual:
            return normalize_text(actual) == normalize_text(name)
        return len(variants) == len(offers) == 1

    scoped = [[] for _ in variants]
    for claim, path in offers:
        if claim.get("itemCondition") is None:
            continue
        identifiers = {
            str(claim[key])
            for key in ("sku", "identifier", "@id")
            if isinstance(claim.get(key), (str, int)) and not isinstance(claim[key], bool)
        } - {""}
        # An exact offer identifier takes precedence over a coincidental equal
        # seller/price on another color or warranty variant.
        exact = [
            index
            for index, item in enumerate(variants)
            if str(item.get("external_id", "")) in identifiers
        ]
        candidates = exact or range(len(variants))
        matching = [index for index in candidates if matches(variants[index], claim)]
        if len(matching) == 1:
            scoped[matching[0]].append(
                {"source": path + ".itemCondition", "raw": deepcopy(claim["itemCondition"])}
            )

    title_evidence = []
    title_text = _text(title)
    for condition, pattern in (
        ("used", r"کارکرده|دست\s*دوم|\b(?:used|pre[ -]?owned)\b"),
        ("refurbished", r"بازسازی\s*شده|ریفربیشد|\brefurbished\b"),
        ("open_box", r"جعبه\s*باز|اپن\s*باکس|\bopen[ -]?box\b"),
    ):
        if re.search(pattern, title_text):
            title_evidence.append(
                {
                    "source": "product.title",
                    "raw": title,
                    "value": "" if NEGATION.search(title_text) else condition,
                }
            )

    for index, variant in enumerate(variants):
        evidence = []
        direct = variant.get("condition")
        if direct is not None:
            evidence.append({"source": "offer_state.condition", "raw": direct})
        if product.get("itemCondition") is not None:
            evidence.append({"source": "jsonld.itemCondition", "raw": product["itemCondition"]})
        evidence.extend(scoped[index])
        evidence.extend(deepcopy(title_evidence))
        for item in evidence:
            item.setdefault("value", condition_claim(item["raw"]))
        values = {item["value"] for item in evidence if item["value"]}
        status = "conflict" if len(values) > 1 else "observed" if values else "missing"
        if len(values) <= 1 and any(not item["value"] for item in evidence):
            status = "ambiguous"
        variant["condition"] = next(iter(values)) if status == "observed" else None
        variant["_condition_evidence"] = {"status": status, "observations": evidence}


def explicit_package(properties, title, model):
    """A package signature requires an explicit statement, never absence of 'bundle'."""
    rows = (
        [
            {"label": label, "value": value, "source": "property"}
            for label, value in properties.items()
        ]
        if isinstance(properties, dict)
        else properties
    )
    observations = []
    for row in rows:
        if _text(row["label"]) in {"package", "نوع بسته بندی", "نوع بسته", "بسته بندی"}:
            observations.append(
                {
                    "source": row.get("source", "property"),
                    "label": row["label"],
                    "raw": deepcopy(row.get("value")),
                }
            )
    for label, value in (("title", title), ("model", model)):
        text = _text(value)
        if re.search(r"بسته\s+استاندارد|\bstandard\s+(?:retail\s+)?package\b", text):
            observations.append(
                {
                    "source": label,
                    "raw": value,
                    "value": "" if NEGATION.search(text) else "standard",
                }
            )
    values = set()
    ambiguous = False
    for item in observations:
        text = _text(item["raw"])
        value = item.get("value") or (
            "standard" if text in {"standard", "استاندارد", "بسته استاندارد"} else ""
        )
        if value:
            item["value"] = value
            values.add(value)
        else:
            ambiguous = True
    text = _text(title) + " " + _text(model)
    if re.search(r"bundle|باندل|به همراه|همراه با|\bkit\b", text):
        observations.append({"source": "title/model", "raw": text})
        ambiguous = True  # Composition unknown: retain the claim, not an invented signature.
    status = "ambiguous" if ambiguous else "observed" if values else "missing"
    return (
        "standard" if status == "observed" else None,
        {"status": status, "observations": observations},
    )
