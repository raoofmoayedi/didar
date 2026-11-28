"""Read clothing offers from public structured data and WooCommerce option state."""

import json
import re
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from catalog.colors import normalize_color
from catalog.profiles import UNKNOWN, normalize_brand, normalize_text

from .approved_identity_mapping import (
    approved_identity_claims,
    approved_mapping_field,
    normalize_source_label,
    normalized_mapped_claim,
)
from .crawlers import (
    JSONLDCrawler,
    _color_evidence,
    _color_observation,
    _remove_shared_color_confirmation,
)
from .http import CrawlError
from .identity_evidence import (
    PUBLIC_IDENTITY_SCOPE,
    description_claims,
    labelled_text_rows,
    schema_claims,
    selected_claim,
    title_claims,
)
from .money import DIGITS, RecordError, normalize_currency, parse_money
from .retailer_claims import _product_nodes
from .retailers import _selected_offer_properties, image_url

ATTRIBUTES = {
    "size",
    "garment_type",
    "gender",
    "material",
    "fit",
    "style",
    "pattern",
    "colorway",
    "package",
    "size_system",
    "size_range",
    "age_group",
    "age_range",
    "article_number",
    "style_code",
    "pack_count",
    "part_number",
    "gtin",
    "package_signature",
    "measurements",
}
PROPERTY_MAP = {
    "size": "size",
    "سایز": "size",
    "اندازه": "size",
    "material": "material",
    "جنس": "material",
    "جنس پارچه": "material",
    "قواره": "fit",
    "تنخور": "fit",
    "pattern": "pattern",
    "طرح": "pattern",
    "style": "style",
    "استایل": "style",
    "size system": "size_system",
    "سیستم سایزبندی": "size_system",
    "نظام سایزبندی": "size_system",
    "age group": "age_group",
    "گروه سنی": "age_group",
    "نوع لباس": "garment_type",
    "جنسیت": "gender",
    "package": "package",
    "نوع بسته بندی": "package",
    "محتویات بسته": "package_signature",
    "package contents": "package_signature",
    "pack_count": "pack_count",
    "تعداد در بسته": "pack_count",
    "article number": "article_number",
    "کد مدل سازنده": "article_number",
    "style code": "style_code",
    "کد طرح سازنده": "style_code",
    "article_number": "article_number",
    "کد محصول سازنده": "article_number",
    "کد کالا سازنده": "article_number",
    "شماره طرح سازنده": "article_number",
    "style_code": "style_code",
    "شماره طرح": "style_code",
    "color": "colorway",
    "colorway": "colorway",
    "رنگ": "colorway",
    "type of garment": "garment_type",
    "gender": "gender",
    "fit": "fit",
    "pack count": "pack_count",
    "pack size": "pack_count",
    "تعداد در بسته بندی": "pack_count",
    "تعداد در پک": "pack_count",
    "brand": "brand",
    "برند": "brand",
    "نام تجاری": "brand",
    "model": "model",
    "مدل": "model",
    "مدل سازنده": "model",
    "manufacturer part number": "part_number",
    "mpn": "part_number",
    "پارت نامبر": "part_number",
    "gtin": "gtin",
    "ean": "gtin",
    "upc": "gtin",
    "measurements": "measurements",
    "اندازه های لباس": "measurements",
}

# Woo's parent Product describes the style. GTIN, MPN and fit measurements
# may identify one specific SKU and are therefore excluded from parent claims.
STYLE_FIELDS = {
    "garment_type",
    "gender",
    "material",
    "fit",
    "pattern",
    "style",
    "article_number",
    "style_code",
    "age_group",
    "age_range",
    "pack_count",
    "package",
    "package_signature",
    "size_system",
    "colorway",
}
SIZE_FIELDS = {"size", "size_system", "size_range", "measurements"}
SKU_FIELDS = SIZE_FIELDS | {"colorway", "gtin", "part_number", "pack_count"}


def _attributes(values):
    # Lists on a product page describe available choices, not a selected size.
    return {
        key: value
        for key, value in values.items()
        if key in ATTRIBUTES
        and isinstance(value, (str, int, float))
        and not isinstance(value, bool)
        and str(value).strip()
    }


def _title_attributes(title, attributes):
    """Use the merchant's actual product heading to refine catalog categories."""
    text = normalize_text(title)
    result = dict(attributes)
    if re.search(r"(?<!\w)ست(?!\w)|دو\s*تکه", text):
        result["garment_type"] = "ست"
    else:
        terms = (
            (r"پولو\s*شرت", "پولوشرت"),
            (r"تی\s*شرت", "تیشرت"),
            (r"سوی\s*شرت", "سویشرت"),
            (r"هودی", "هودی"),
            (r"کاپشن|پافر", "کاپشن"),
            (r"مانتو", "مانتو"),
            (r"شومیز|بلوز", "بلوز"),
            (r"پیراهن", "پیراهن"),
            (r"شلوار", "شلوار"),
            (r"دامن", "دامن"),
            (r"(?<!\w)کت(?!\w)", "کت"),
        )
        matches = [value for pattern, value in terms if re.search(pattern, text)]
        if len(matches) == 1:
            result["garment_type"] = matches[0]
        elif len(matches) > 1 and re.search(r"(?<!\w)و(?!\w)", text):
            result["garment_type"] = "ست"
    genders = [value for value in ("زنانه", "مردانه", "دخترانه", "پسرانه") if value in text]
    if len(genders) == 1:
        result["gender"] = genders[0]
    return result


def _property_field(label):
    normalized = normalize_text(label)
    return PROPERTY_MAP.get(normalized) or (
        normalized if normalized in ATTRIBUTES | {"brand", "model"} else None
    )


def _scalar_property(field, value):
    if isinstance(value, dict):
        unit = value.get("unitText")
        value = value.get("value", value.get("@value"))
        if unit and isinstance(value, (str, int, float)):
            value = f"{value} {unit}"
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    text = normalize_text(value)
    if text in UNKNOWN or text in {
        "-",
        "—",
        "متنوع",
        "انتخاب کنید",
        "*",
        "any",
        "all",
        "all sizes",
        "all colors",
        "هر سایز",
        "هر رنگ",
        "همه سایزها",
        "همه سایز ها",
        "همه رنگ ها",
        "تمام سایزها",
        "متغیر",
        "تصادفی",
    }:
        return None
    # Composition/material may legitimately contain several fibres. For
    # option-valued identity fields a list of choices is not a selected value.
    if field in {"brand", "model"} and text in {
        "unbranded",
        "no brand",
        "generic",
        "بدون برند",
        "متفرقه",
    }:
        return None
    if field not in {"material", "measurements", "package_signature"} and re.search(
        r"[,،;؛|\n]", str(value)
    ):
        return None
    if field in {"colorway", "size", "size_system"} and "/" in text:
        return None
    return value


def _style_properties(root, product):
    """Explicit values on the primary style, excluding recommendation tables."""
    rows = []
    for row in root.select(
        ".woocommerce-product-attributes-item, .woocommerce-product-attributes tr"
    ):
        if row.find_parent(class_=re.compile(r"^(related|upsells|cross-sells)$")):
            continue
        label, cell = row.select_one("th"), row.select_one("td")
        if not label or not cell:
            continue
        name = label.get_text(" ", strip=True)
        field = _property_field(name)
        if not field or (field != "material" and len(cell.select("a")) > 1):
            continue
        value = _scalar_property(field, cell.get_text(" ", strip=True))
        if value is not None:
            rows.append(
                {"label": field, "value": value, "source": f"woocommerce.product_properties.{name}"}
            )
    additional = product.get("additionalProperty", [])
    if isinstance(additional, dict):
        additional = [additional]
    for index, property_ in enumerate(additional if isinstance(additional, list) else []):
        if not isinstance(property_, dict):
            continue
        name = property_.get("name") or property_.get("propertyID")
        field = _property_field(name)
        if not field:
            continue
        value = _scalar_property(field, property_.get("value"))
        if value is not None:
            rows.append(
                {
                    "label": field,
                    "value": value,
                    "source": f"woocommerce.product_schema.additionalProperty.{index}.{name}",
                }
            )
    return rows


def _entity_value(field, schema_value, properties):
    if isinstance(schema_value, dict):
        schema_value = schema_value.get("name") or schema_value.get("value")
    observed = [
        value
        for value in [schema_value, *[row["value"] for row in properties if row["label"] == field]]
        if _scalar_property(field, value) is not None
    ]
    normalizer = normalize_brand if field == "brand" else normalize_text
    conflict = len({normalizer(value) for value in observed}) > 1
    return (str(observed[0]) if observed and not conflict else ""), conflict


def _qualified_size(raw, source):
    """A named size system is observable when printed as part of the size."""
    text = normalize_text(raw).replace("٫", ".")
    systems = {
        "eu": "eu",
        "uk": "uk",
        "us": "us",
        "اروپایی": "eu",
        "انگلیسی": "uk",
        "امریکایی": "us",
        "آمریکایی": "us",
    }
    names = "|".join(systems)
    match = re.fullmatch(rf"(?:سایز\s+)?({names})\s*(?:size\s+)?[- ]?\s*(\d+(?:\.\d+)?)", text)
    if match:
        system, size = match.groups()
    else:
        match = re.fullmatch(rf"(\d+(?:\.\d+)?)\s*({names})", text)
        if not match:
            return raw, []
        size, system = match.groups()
    return size, [
        {**selected_claim("size", raw, source), "value": size},
        {**selected_claim("size_system", raw, source), "value": systems[system]},
    ]


def _description_text(row, variant_id):
    description = row.get("variation_description")
    if not isinstance(description, str) or not description.strip() or len(description) > 16000:
        return []
    soup = BeautifulSoup(description, "html.parser")
    for node in soup.select("script, style, noscript, template"):
        node.decompose()
    for node in soup.select("br"):
        node.replace_with("\n")
    for node in soup.select("p, li, div, h2, h3, h4"):
        node.append("\n")
    text = "\n".join(
        line.strip() for line in soup.get_text(" ").splitlines() if line.strip()
    ).strip()
    return (
        [{"source": f"woocommerce.variation.{variant_id}.variation_description", "text": text}]
        if 0 < len(text) <= 4000
        else []
    )


def _same_page(left, right):
    a, b = urlsplit(left), urlsplit(right)
    return (a.scheme, a.netloc, unquote(a.path).rstrip("/")) == (
        b.scheme,
        b.netloc,
        unquote(b.path).rstrip("/"),
    )


def _product_schema(soup, title, url):
    candidates = []
    for product in _product_nodes(soup):
        declared = product.get("url")
        if isinstance(declared, str) and not _same_page(urljoin(url, declared), url):
            continue
        if normalize_text(product.get("name")) == normalize_text(title):
            candidates.append(product)
    return candidates[0] if len(candidates) == 1 else {}


def _currency(nodes):
    currencies = set()
    for node in nodes:
        for token in re.findall(
            r"تومان|تومن|ریال|\bIRT\b|\bIRR\b", node.get_text(" ", strip=True), re.I
        ):
            currencies.add(normalize_currency(token))
    return next(iter(currencies)) if len(currencies) == 1 else None


def _display_amount(markup, currency):
    soup = BeautifulSoup(markup, "html.parser")
    amounts = soup.select("ins .woocommerce-Price-amount") or [
        node for node in soup.select(".woocommerce-Price-amount") if not node.find_parent("del")
    ]
    if not amounts:
        return None
    values = set()
    for node in amounts:
        text = node.get_text(" ", strip=True).translate(DIGITS)
        numbers = re.findall(r"\d[\d,٬.٫\s]*", text)
        if len(numbers) != 1:
            return None
        try:
            values.add(parse_money(numbers[0].strip(), currency))
        except RecordError:
            return None
    return next(iter(values)) if len(values) == 1 else None


def _option_labels(form):
    labels = {}
    for select in form.select("select[name]"):
        name = select["name"]
        if not name.startswith("attribute_"):
            continue
        options = labels.setdefault(name, {})
        for option in select.select("option[value]"):
            value = option["value"]
            if not value:
                continue
            label = option.get_text(" ", strip=True)
            if value in options and options[value] != label:
                options[value] = ""  # Conflicting display labels are unresolved.
            else:
                options[value] = label
    return labels


def _primary_prices(root):
    return root.select(
        ".summary-inner > p.price, .summary > p.price, "
        ".wd-single-price.elementor-widget-wd_single_product_price "
        "> .elementor-widget-container > p.price"
    )


def _product_photo(url, value):
    if not isinstance(value, str) or not value:
        return ""
    photo = image_url(url, value)
    path = unquote(urlsplit(photo).path).lower()
    if (
        len(photo) > 500
        or "woocommerce-placeholder" in path
        or urlsplit(photo).scheme not in {"http", "https"}
    ):
        return ""
    return photo


def _option_name(key):
    return normalize_text(unquote(key).removeprefix("attribute_").removeprefix("pa_"))


def _dimension(key, config=None):
    name = _option_name(key)
    return (
        {
            "color": "colorway",
            "colors": "colorway",
            "رنگ": "colorway",
            "colorway": "colorway",
            "size": "size",
            "sizes": "size",
            "سایز": "size",
            "اندازه": "size",
            "size_system": "size_system",
            "size system": "size_system",
            "سیستم سایزبندی": "size_system",
            "material": "material",
            "جنس": "material",
            "fit": "fit",
            "قواره": "fit",
            "pattern": "pattern",
            "طرح": "pattern",
            "pack_count": "pack_count",
            "تعداد در بسته": "pack_count",
            "age_group": "age_group",
            "گروه سنی": "age_group",
            "article_number": "article_number",
            "style_code": "style_code",
        }.get(name)
        or _property_field(name)
        or approved_mapping_field(config, "clothing", name)
    )


def _selected_options(row, labels, variant_id, config=None):
    """Resolve exactly what this variation selects; wildcard rows remain incomplete."""
    selected, claims, unresolved, raw_rows = {}, [], [], []
    conflicts = set()
    for key in sorted(set(labels) | set(row)):
        value = row.get(key)
        builtin = _dimension(key)
        dimension = builtin or _dimension(key, config)
        display = labels.get(key, {}).get(str(value), "") if value else ""
        source = f"woocommerce.variation.{variant_id}.attributes.{key}"
        if display and _scalar_property(dimension or "option", display) is not None:
            raw_rows.append({"label": _option_name(key), "value": display, "source": source})
        if not dimension or dimension not in ATTRIBUTES or not _scalar_property(dimension, display):
            unresolved.append(key)
            continue
        mapped = None
        if not builtin:
            name = _option_name(key)
            mapped = normalized_mapped_claim("clothing", name, display, dimension, source)
            if mapped is None:
                unresolved.append(key)
                continue
            mapped["approved_mapping"] = {
                "category": "clothing",
                "label": normalize_source_label(name),
                "field": dimension,
            }
        if dimension == "size":
            option, facts = _qualified_size(display, source)
        else:
            option, facts = mapped["value"] if mapped else display, []
        if mapped and facts:
            for fact in facts:
                fact.update(
                    raw_label=mapped["raw_label"], approved_mapping=mapped["approved_mapping"]
                )
        claims.extend(facts or [mapped or selected_claim(dimension, display, source)])
        normalize = normalize_color if dimension == "colorway" else normalize_text
        if dimension in selected and normalize(selected[dimension]) != normalize(option):
            conflicts.add(dimension)
            unresolved.append(key)
        else:
            selected[dimension] = option
    for dimension in conflicts:
        selected.pop(dimension, None)
    return selected, claims, unresolved, raw_rows


def _size_claims(claims):
    normalized = []
    for claim in claims:
        if claim["field"] == "size":
            _, facts = _qualified_size(claim["raw"], claim["source"])
            if facts:
                for fact in facts:
                    fact.update(
                        {
                            key: claim[key]
                            for key in ("raw_label", "approved_mapping")
                            if key in claim
                        }
                    )
                normalized.extend(facts)
                continue
        normalized.append(claim)
    return normalized


def _consistent_fact(claims, field):
    values = [claim.get("value", claim["raw"]) for claim in claims if claim["field"] == field]
    if field == "colorway":
        return _selected_color_evidence(claims)["value"]
    return values[0] if values and len({normalize_text(value) for value in values}) == 1 else ""


def _selected_color_evidence(claims):
    return _color_evidence(
        [
            {
                **_color_observation(claim.get("value", claim["raw"]), claim["source"]),
                "raw": claim["raw"],
            }
            for claim in claims
            if claim["field"] == "colorway"
        ]
    )


def _discard_size_claims(variant):
    variant["_selected_identity"] = [
        claim
        for claim in variant.get("_selected_identity", [])
        if claim.get("field") not in SIZE_FIELDS
    ]


class ClothingCrawler(JSONLDCrawler):
    parser_version = "clothing-2"

    def records(self):
        from .merchants import robots_client

        _, self.url_guard = robots_client(self.source)
        self.fetch_concurrency = 2
        yield from super().records()

    def parse_html(self, html, url, defaults=None, mapping=None):
        defaults = defaults or {}
        soup = BeautifulSoup(html, "html.parser")
        forms = soup.select("form.variations_form")
        if forms:
            if len(forms) != 1:
                raise CrawlError("Ambiguous clothing variation forms")
            yield self._woocommerce(soup, forms[0], url, defaults)
            return

        # Custom shops may publish only an overall product quote. Retain it as
        # an observation without assigning stock to an unobserved size/color.
        field_map = {**PROPERTY_MAP, **(mapping or {})}
        primary = [
            record
            for record in super().parse_html(html, url, defaults, field_map)
            if _same_page(record["url"], url)
        ]
        if len(primary) != 1:
            raise CrawlError("Clothing page has no unique primary structured product")
        record = primary[0]
        record["url"] = url
        record["image_url"] = _product_photo(url, record.get("image_url"))
        record["attributes"] = _title_attributes(
            record["title"], _attributes(record.get("attributes", {}))
        )
        record["_parser_version"] = self.parser_version
        record["_variants_complete"] = False
        schema = record.get("_jsonld", {})
        types = schema.get("@type", [])
        types = [types] if isinstance(types, str) else types
        grouped = bool(schema.get("hasVariant")) or any(
            str(value).rsplit("/", 1)[-1] == "ProductGroup" for value in types
        )
        if grouped:
            # A group may advertise a size/color chosen in its default display.
            # Only a selected leaf/offer can supply those facts.
            for field in SKU_FIELDS:
                record["attributes"].pop(field, None)
        for variant in record["variants"]:
            variant["image_url"] = _product_photo(url, variant.get("image_url"))
            if not variant["image_url"] or not variant.get("color"):
                variant.pop("_image_color_confirmed", None)
            variant["attributes"] = _title_attributes(
                variant.get("title") or record["title"], _attributes(variant.get("attributes", {}))
            )
            selected_title = variant.get("_selected_entity", {}).get("title")
            if selected_title:
                variant.setdefault("_selected_identity", []).extend(
                    {**selected_claim(key, selected_title, "schema.product.name"), "value": value}
                    for key, value in _title_attributes(selected_title, {}).items()
                )
            facts = _size_claims(variant.get("_selected_identity", []))
            variant["_selected_identity"] = facts
            if grouped:
                # Do not retain the parent's default size/color/identifiers.
                for field in SKU_FIELDS:
                    variant["attributes"].pop(field, None)
                    selected = (
                        variant.get("color", "")
                        if field == "colorway"
                        else _consistent_fact(facts, field)
                    )
                    if selected != "":
                        variant["attributes"][field] = selected
            elif selected_size := _consistent_fact(facts, "size"):
                variant["attributes"]["size"] = selected_size
            if self.source.config.get("page_level_offers") is True:
                status = (
                    str(variant.get("availability", "")).rsplit("/", 1)[-1].lower().replace("_", "")
                )
                if status in {"outofstock", "discontinued", "soldout"}:
                    variant["price"] = None
                for field in SKU_FIELDS:
                    variant["attributes"].pop(field, None)
                    record["attributes"].pop(field, None)
                variant["color"] = ""
                variant.pop("_image_color_confirmed", None)
                variant.setdefault("_color_evidence", {"observations": []}).update(
                    status="page_quote_only", value=""
                )
                variant["_selected_identity"] = [
                    claim
                    for claim in variant["_selected_identity"]
                    if claim.get("field") not in SKU_FIELDS
                ]
                variant.pop("_selected_text", None)
                variant["availability"] = "unknown"
                variant["_offer_scope"] = "page_quote_only"
        roots = [root for root in soup.select("[id^='product-'].product") if root.select_one("h1")]
        if (
            len(roots) == 1
            and len(record["variants"]) == 1
            and self.source.config.get("page_level_offers") is not True
        ):
            self._simple_woocommerce(record, roots[0], grouped=grouped)
        elif self.source.config.get("woocommerce_ui") is True:
            raise CrawlError("Missing unique primary WooCommerce purchase details")
        yield record

    @staticmethod
    def _simple_woocommerce(record, root, *, grouped=False):
        """The displayed single-product cash price is authoritative for Woo shops."""
        number = re.fullmatch(r"product-(\d+)", root.get("id", ""))
        heading = root.select_one("h1.product_title, h1")
        if not number or not heading:
            raise CrawlError("Missing WooCommerce product identity")
        variant = record["variants"][0]
        price_nodes = _primary_prices(root)
        currency = _currency(price_nodes)
        amount = (
            _display_amount("".join(str(node) for node in price_nodes), currency)
            if currency
            else None
        )
        raw_availability = (
            str(variant.get("availability", "")).rsplit("/", 1)[-1].lower().replace("_", "")
        )
        purchase = root.select_one(
            ".summary form.cart .single_add_to_cart_button, "
            ".wd-single-add-cart form.cart .single_add_to_cart_button"
        )
        can_buy = bool(
            purchase
            and not purchase.has_attr("disabled")
            and "disabled" not in purchase.get("class", [])
            and not purchase.find_parent(class_="wd-section-disabled")
        )
        stock = "out_of_stock" if raw_availability == "outofstock" else "unknown"
        if raw_availability == "instock" and can_buy:
            stock = "in_stock"
        variant.update(
            external_id="simple",
            title=heading.get_text(" ", strip=True),
            price=amount if stock == "in_stock" else None,
            currency="IRT",
            price_kind="cash" if stock == "in_stock" and amount else "unknown",
            availability=stock,
        )
        # Woo product attribute tables may enumerate sizes without inventory.
        # A direct selected Product or Offer size is meaningful even for one
        # simple purchase control; do not erase that explicit observation.
        explicit_size = any(
            claim.get("field") == "size"
            and str(claim.get("source", "")).startswith(("schema.product.", "schema.offer."))
            for claim in variant.get("_selected_identity", [])
        )
        if grouped or not explicit_size:
            for field in SIZE_FIELDS:
                record["attributes"].pop(field, None)
                variant["attributes"].pop(field, None)
            _discard_size_claims(variant)
        record.update(external_id=number[1], title=variant["title"], _variants_complete=True)

    def _woocommerce(self, soup, form, url, defaults):
        identifier = str(form.get("data-product_id", ""))
        if not re.fullmatch(r"\d+", identifier):
            raise CrawlError("Missing WooCommerce product identifier")
        root = form.find_parent(id=f"product-{identifier}") or form.find_parent(class_="product")
        heading = root.select_one("h1.product_title, h1") if root else None
        if not heading or not heading.get_text(strip=True):
            raise CrawlError("Missing primary clothing product heading")
        title = heading.get_text(" ", strip=True)
        product = _product_schema(soup, title, url)
        product_properties = _style_properties(root, product)
        brand, brand_conflict = _entity_value("brand", product.get("brand"), product_properties)
        model, model_conflict = _entity_value("model", product.get("model"), product_properties)
        attributes = _title_attributes(title, _attributes(defaults.get("attributes", {})))
        for field in SKU_FIELDS:
            attributes.pop(field, None)
        gallery = root.select_one(
            ".woocommerce-product-gallery__image:not(.woocommerce-product-gallery__image--placeholder) img, "
            ".woocommerce-product-gallery img.wp-post-image, img.wp-post-image"
        )
        hero = (
            _product_photo(url, gallery.get("data-large_image") or gallery.get("src"))
            if gallery
            else ""
        )
        if not hero:
            hero = product.get("image", "")
            if isinstance(hero, list):
                hero = hero[0] if hero else ""
            if isinstance(hero, dict):
                hero = hero.get("url", "")
        hero = _product_photo(url, hero)
        labels = _option_labels(form)
        raw = form.get("data-product_variations")
        try:
            state = json.loads(raw) if raw else None
        except (ValueError, TypeError) as error:
            raise CrawlError("Invalid public clothing variation state") from error
        attribute_keys = set(labels)
        if isinstance(state, list):
            for row in state:
                if not isinstance(row, dict) or not isinstance(row.get("attributes"), dict):
                    raise CrawlError("Invalid clothing variation record")
                attribute_keys.update(row["attributes"])
        variable_fields = {_dimension(key, self.source.config) for key in attribute_keys}
        variable_fields.discard(None)
        shared_fields = STYLE_FIELDS - variable_fields
        if variable_fields & {"pack_count", "package"}:
            shared_fields -= {"package", "package_signature", "pack_count"}
        if "age_group" in variable_fields:
            shared_fields.discard("age_range")
        for field in variable_fields:
            attributes.pop(field, None)
        product_facts = [
            claim
            for claim in schema_claims(
                product,
                "woocommerce.product_schema",
                category="clothing",
                properties=product_properties,
            )
            if claim["field"] in shared_fields
            and _scalar_property(claim["field"], claim["raw"]) is not None
        ]
        product_facts.extend(
            {**selected_claim(key, title, "woocommerce.product_heading"), "value": value}
            for key, value in _title_attributes(title, {}).items()
            if key in shared_fields
        )
        product_facts.extend(
            claim
            for claim in title_claims("clothing", title, "woocommerce.product_heading")
            if claim["field"] in shared_fields
        )
        for field in shared_fields:
            if observed := _consistent_fact(product_facts, field):
                attributes.setdefault(field, observed)
        # A declared manufacturer article/style code can identify the style
        # when the retailer has no separate model value. Local SKUs cannot.
        if not model_conflict:
            model = (
                model
                or _consistent_fact(product_facts, "article_number")
                or _consistent_fact(product_facts, "style_code")
            )
        primary_prices = _primary_prices(root)
        currency = _currency(primary_prices)
        variants = []
        if isinstance(state, list) and state:
            seen = set()
            for row in state:
                variant_id = str(row.get("variation_id", ""))
                if not re.fullmatch(r"\d+", variant_id) or variant_id in seen:
                    raise CrawlError("Missing or duplicate clothing variation identifier")
                seen.add(variant_id)
                choices, option_facts, unresolved, selected_properties = _selected_options(
                    row["attributes"], labels, variant_id, self.source.config
                )
                unresolved_fields = variable_fields - choices.keys()
                variation_properties = _selected_offer_properties(
                    row, f"woocommerce.variation.{variant_id}"
                )
                selected_properties.extend(variation_properties)
                selected_facts = _size_claims(
                    [
                        claim
                        for claim in schema_claims(
                            row, f"woocommerce.variation.{variant_id}", category="clothing"
                        )
                        if claim["field"] not in unresolved_fields
                        and (claim["field"] not in SIZE_FIELDS or "size" not in unresolved_fields)
                    ]
                )
                selected_facts.extend(option_facts)
                selected_facts.extend(product_facts)
                selected_facts.extend(
                    _size_claims(
                        [
                            claim
                            for claim in approved_identity_claims(
                                "clothing",
                                variation_properties,
                                self.source.config,
                                f"woocommerce.variation.{variant_id}",
                            )
                            if claim["field"] not in unresolved_fields
                            and (
                                claim["field"] not in SIZE_FIELDS or "size" not in unresolved_fields
                            )
                        ]
                    )
                )
                if brand_conflict:
                    unresolved.append("product_brand_conflict")
                if model_conflict:
                    unresolved.append("product_model_conflict")
                row_brand, _ = _entity_value("brand", row.get("brand"), [])
                row_model, _ = _entity_value("model", row.get("model"), [])
                selected_brand = row_brand or brand
                if (
                    brand
                    and selected_brand
                    and normalize_brand(brand) != normalize_brand(selected_brand)
                ):
                    unresolved.append("brand_conflict")
                selected_text = _description_text(row, variant_id) if not unresolved else []
                for block in selected_text:
                    selected_facts.extend(
                        _size_claims(
                            [
                                claim
                                for claim in description_claims(
                                    "clothing", block["text"], block["source"]
                                )
                                if _scalar_property(claim["field"], claim["raw"]) is not None
                            ]
                        )
                    )
                    selected_facts.extend(
                        _size_claims(
                            approved_identity_claims(
                                "clothing",
                                labelled_text_rows(block["text"], block["source"]),
                                self.source.config,
                                block["source"],
                            )
                        )
                    )
                selected_model = (
                    row_model
                    or model
                    or _consistent_fact(selected_facts, "article_number")
                    or _consistent_fact(selected_facts, "style_code")
                    or _consistent_fact(selected_facts, "part_number")
                )
                color_evidence = _selected_color_evidence(selected_facts)
                color = color_evidence["value"]
                size = _consistent_fact(selected_facts, "size")
                if "colorway" in variable_fields and "colorway" not in choices:
                    color = ""
                    color_evidence.update(status="unresolved", value="")
                if "size" in variable_fields and "size" not in choices:
                    size = ""
                stock = "unknown"
                if row.get("is_in_stock") is False:
                    stock = "out_of_stock"
                elif (
                    row.get("is_in_stock") is True
                    and row.get("is_purchasable") is True
                    and row.get("variation_is_active") is not False
                    and row.get("variation_is_visible") is not False
                    and row.get("backorders_allowed") is not True
                ):
                    stock = "in_stock"

                price_markup = row.get("price_html", "")
                price_document = (
                    BeautifulSoup(price_markup, "html.parser")
                    if isinstance(price_markup, str)
                    else BeautifulSoup("", "html.parser")
                )
                variant_currency = _currency([price_document]) or currency
                amount = None
                if stock == "in_stock" and variant_currency:
                    try:
                        amount = parse_money(row.get("display_price"), variant_currency)
                    except RecordError:
                        pass
                    explicit = (
                        _display_amount(price_markup, variant_currency)
                        if isinstance(price_markup, str) and price_markup.strip()
                        else None
                    )
                    if explicit is not None and explicit != amount:
                        amount = None
                image = row.get("image") or {}
                photo = (
                    _product_photo(url, image.get("full_src") or image.get("src"))
                    if isinstance(image, dict)
                    else ""
                )
                variants.append(
                    {
                        "external_id": variant_id,
                        "brand": selected_brand,
                        "model": selected_model,
                        "attributes": {"size": size} if size else {},
                        "color": color,
                        "_color_evidence": color_evidence,
                        "image_url": photo,
                        "price": amount,
                        "currency": "IRT",
                        "price_kind": "cash" if amount else "unknown",
                        "availability": stock,
                        "condition": product.get("itemCondition"),
                        "_option_evidence": row["attributes"],
                        "_selected_identity": selected_facts,
                        "_selected_properties": selected_properties,
                        "_selected_text": selected_text,
                        "_selected_entity": {
                            "brand": selected_brand,
                            "model": selected_model,
                            "title": title,
                            "source": f"woocommerce.variation.{variant_id}",
                            "unresolved_options": unresolved,
                        },
                        "_image_evidence": {"source": "merchant_variation", "url": photo},
                        "_price_evidence": {
                            "display_price": row.get("display_price"),
                            "currency": variant_currency,
                        },
                    }
                )
                if photo and color and photo != hero:
                    variants[-1]["_image_color_confirmed"] = True
        else:
            # An AJAX-only variable catalogue does not establish a purchasable
            # size or price. Preserve the page and retry on the next refresh.
            variants.append(
                {
                    "external_id": "unresolved",
                    "price": None,
                    "currency": "IRT",
                    "availability": "unknown",
                    "price_kind": "unknown",
                }
            )
        _remove_shared_color_confirmation(variants)
        return {
            "external_id": identifier,
            "url": url,
            "title": title,
            "category": "clothing",
            "brand": brand,
            "model": model,
            "attributes": attributes,
            "image_url": hero,
            "variants": variants,
            "_parser_version": self.parser_version,
            "_identity_source_scope": PUBLIC_IDENTITY_SCOPE,
            "_variants_complete": bool(isinstance(state, list) and state),
            "_retailer_evidence": {
                "product_id": identifier,
                "option_labels": labels,
                "product_properties": product_properties,
            },
        }
