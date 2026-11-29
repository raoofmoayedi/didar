"""Read selected clothing offers from Modiseh's public product page state."""

import json
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from catalog.colors import normalize_color
from catalog.profiles import normalize_text

from .clothing_crawler import (
    STYLE_FIELDS,
    ClothingCrawler,
    _product_photo,
    _property_field,
    _qualified_size,
    _scalar_property,
    _selected_color_evidence,
    _title_attributes,
)
from .crawlers import _remove_shared_color_confirmation
from .http import CrawlError
from .identity_evidence import PUBLIC_IDENTITY_SCOPE, selected_claim, title_claims
from .money import RecordError, parse_money

_FLIGHT_SCRIPT = re.compile(r"\s*self\.__next_f\.push\((.*)\);?\s*", re.S)
_FLIGHT_ROW = re.compile(r'(?<![0-9a-f])([0-9a-f]+):(?=\["\$")')


def _selected_product(soup, slug):
    chunks = []
    for script in soup.find_all("script"):
        match = _FLIGHT_SCRIPT.fullmatch(script.string or "")
        if not match:
            continue
        try:
            values = json.loads(match[1])
        except ValueError:
            continue
        if isinstance(values, list) and len(values) > 1 and isinstance(values[1], str):
            chunks.append(values[1])
    text = "".join(chunks)
    products = []
    decoder = json.JSONDecoder()
    for match in _FLIGHT_ROW.finditer(text):
        try:
            root, _ = decoder.raw_decode(text, match.end())
        except ValueError:
            continue
        pending = [root]
        while pending:
            node = pending.pop()
            if isinstance(node, dict):
                product = node.get("product")
                if isinstance(product, dict) and product.get("slug") == slug:
                    products.append((match[1], product))
                pending.extend(node.values())
            elif isinstance(node, list):
                pending.extend(node)
    if len(products) != 1:
        raise CrawlError("Modiseh page has no unique selected product state")
    return products[0]


def _currency(soup, product, slug):
    """Verify the units in the variant state against the same page's declared price."""
    price = product.get("price")
    if not isinstance(price, dict) or type(price.get("final")) is not int:
        raise CrawlError("Modiseh product price is missing")
    expected = set()
    condition = None
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            node = json.loads(script.get_text())
            if not isinstance(node, dict) or node.get("@type") != "Product":
                continue
            offer = node.get("offers")
            if (
                not isinstance(offer, dict)
                or urlsplit(offer.get("url", "")).path.rstrip("/").split("/")[-1] != slug
            ):
                continue
            expected.add(parse_money(offer.get("price"), offer.get("priceCurrency")))
            condition = offer.get("itemCondition")
        except (TypeError, ValueError, RecordError):
            continue
    if len(expected) != 1 or not (amount := next(iter(expected))):
        raise CrawlError("Modiseh product has no verified price unit")
    if price["final"] == amount:
        return "IRT", condition
    if price["final"] == amount * 10:
        return "IRR", condition
    raise CrawlError("Modiseh state and structured price disagree")


def _options(product):
    result = {}
    for option in product.get("options", []):
        key = option.get("key")
        if key not in {"size", "color"}:
            continue
        labels = {}
        for value in option.get("options", []):
            label = value.get("label")
            identifier = str(value.get("value", ""))
            if not identifier or not isinstance(label, str) or not label.strip():
                continue
            if identifier in labels and labels[identifier] != label:
                raise CrawlError("Conflicting Modiseh option labels")
            labels[identifier] = label
        result[key] = labels
    return result


def _photo(url, images):
    if not isinstance(images, list):
        return "", ""
    for image in images:
        if isinstance(image, dict) and (photo := _product_photo(url, image.get("src"))):
            return photo, str(image.get("alt") or "")
    return "", ""


class ModisehCrawler(ClothingCrawler):
    parser_version = "modiseh-clothing-1"

    def parse_html(self, html, url, defaults=None, mapping=None):
        slug = urlsplit(url).path.rstrip("/").split("/")[-1]
        soup = BeautifulSoup(html, "html.parser")
        row_id, product = _selected_product(soup, slug)
        if "clothes" not in str(product.get("categoryPath", "")).split("/"):
            raise CrawlError("Modiseh product is outside the configured clothing category")
        title = product.get("title")
        identifier = str(product.get("id", ""))
        brand = product.get("brand", {}).get("name", "")
        if not title or not identifier or not isinstance(brand, str) or not brand.strip():
            raise CrawlError("Modiseh selected product identity is incomplete")
        currency, condition = _currency(soup, product, slug)
        options = _options(product)
        variable = {option.get("code") for option in product.get("superAttributes", [])}
        if "size" not in variable or not options.get("size"):
            raise CrawlError("Modiseh selected sizes are missing")
        shared = []
        for row in product.get("specs", []):
            field = _property_field(row.get("label", ""))
            raw = row.get("value")
            if field not in STYLE_FIELDS or _scalar_property(field, raw) is None:
                continue
            if field == "colorway" and "color" in variable:
                continue
            shared.append(selected_claim(field, raw, f"modiseh.product.specs.{row['label']}"))
        shared.extend(
            {**selected_claim(field, title, "modiseh.product.title"), "value": value}
            for field, value in _title_attributes(title, {}).items()
        )
        shared.extend(title_claims("clothing", title, "modiseh.product.title"))
        hero, _ = _photo(url, product.get("gallery"))
        variants = []
        seen = set()
        rows = product.get("variants")
        if not isinstance(rows, list) or not rows:
            raise CrawlError("Modiseh page has no independent sellable variants")
        for row in rows:
            external_id = str(row.get("simpleId", ""))
            if not external_id.isdigit() or external_id in seen:
                raise CrawlError("Missing or duplicate Modiseh variant ID")
            seen.add(external_id)
            path = f"modiseh.variant.{external_id}"
            selected = row.get("optionValues", {})
            raw_size = options["size"].get(str(selected.get("size", "")), "")
            size, size_claims = _qualified_size(raw_size, f"{path}.optionValues.size")
            if not _scalar_property("size", size):
                size, size_claims = "", []
            elif not size_claims:
                size_claims = [selected_claim("size", raw_size, f"{path}.optionValues.size")]
            claims = [*shared, *size_claims]
            if "color" in variable:
                label = options.get("color", {}).get(str(selected.get("color", "")), "")
                if label:
                    claims.append(selected_claim("colorway", label, f"{path}.optionValues.color"))
            evidence = _selected_color_evidence(claims)
            color = evidence["value"]
            photo, alt = _photo(url, row.get("images"))
            quantity = row.get("qty")
            available = row.get("available")
            stock = "unknown"
            if available is True and type(quantity) is int and quantity > 0:
                stock = "in_stock"
            elif available is False and type(quantity) is int and quantity == 0:
                stock = "out_of_stock"
            price = row.get("price")
            if price == f"${row_id}:props:children:props:product:price":
                price = product["price"]
            amount = None
            if stock == "in_stock" and color and size and photo and isinstance(price, dict):
                try:
                    amount = parse_money(price.get("final"), currency)
                except RecordError:
                    pass
            photo_matches = bool(
                photo
                and color
                and (
                    "color" not in variable
                    or re.search(
                        r"(?<!\w)" + re.escape(normalize_color(color)) + r"(?!\w)",
                        normalize_text(alt),
                    )
                )
            )
            variants.append(
                {
                    "external_id": external_id,
                    "attributes": {"size": size} if size else {},
                    "brand": brand,
                    "model": "",
                    "color": color,
                    "price": amount,
                    "currency": "IRT",
                    "price_kind": "cash" if amount else "unknown",
                    "availability": stock,
                    "condition": condition,
                    "marketplace_seller": row.get("sellerName") or "",
                    "image_url": photo,
                    "_image_color_confirmed": photo_matches,
                    "_color_evidence": evidence,
                    "_image_evidence": {"source": f"{path}.images", "url": photo, "alt": alt},
                    "_option_evidence": selected,
                    "_selected_identity": claims,
                    "_selected_entity": {
                        "brand": brand,
                        "model": "",
                        "title": title,
                        "source": path,
                    },
                    "_price_evidence": {
                        "source": f"{path}.price",
                        "currency": currency,
                        "raw": price,
                    },
                    "_stock_evidence": {"source": path, "available": available, "qty": quantity},
                }
            )
        _remove_shared_color_confirmation(variants)
        for variant in variants:
            if not variant.get("_image_color_confirmed"):
                variant["price"] = None
                variant["price_kind"] = "unknown"
        yield {
            "external_id": identifier,
            "url": url,
            "title": title,
            "brand": brand,
            "model": "",
            "category": "clothing",
            "attributes": _title_attributes(title, {}),
            "image_url": hero,
            "variants": variants,
            "_parser_version": self.parser_version,
            "_identity_source_scope": PUBLIC_IDENTITY_SCOPE,
            "_variants_complete": True,
            "_retailer_evidence": {"options": options, "properties": product.get("specs", [])},
        }
