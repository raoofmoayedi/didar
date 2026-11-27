"""Read clothing offers from public structured data and WooCommerce option state."""

import json
import re
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from catalog.profiles import normalize_text

from .crawlers import JSONLDCrawler
from .http import CrawlError
from .identity_evidence import PUBLIC_IDENTITY_SCOPE, property_claims, schema_claims, selected_claim
from .money import DIGITS, RecordError, normalize_currency, parse_money
from .retailer_claims import _product_nodes
from .retailers import image_url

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
    "pack_count": "pack_count",
    "تعداد در بسته": "pack_count",
    "article number": "article_number",
    "کد مدل سازنده": "article_number",
    "style code": "style_code",
    "کد طرح سازنده": "style_code",
}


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
    return {
        select["name"]: {
            option["value"]: option.get_text(" ", strip=True)
            for option in select.select("option[value]")
            if option["value"]
        }
        for select in form.select("select[name]")
        if select["name"].startswith("attribute_")
    }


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


def _dimension(key):
    name = normalize_text(unquote(key).removeprefix("attribute_").removeprefix("pa_"))
    return {
        "color": "color",
        "colors": "color",
        "رنگ": "color",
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
    }.get(name)


def _discard_size_claims(variant):
    variant["_selected_identity"] = [
        claim
        for claim in variant.get("_selected_identity", [])
        if claim.get("field") not in {"size", "size_system", "size_range", "measurements"}
    ]


class ClothingCrawler(JSONLDCrawler):
    parser_version = "clothing-1"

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
            record["attributes"].pop("size", None)
        for variant in record["variants"]:
            variant["image_url"] = _product_photo(url, variant.get("image_url"))
            variant["attributes"] = _title_attributes(
                variant.get("title") or record["title"], _attributes(variant.get("attributes", {}))
            )
            selected_title = variant.get("_selected_entity", {}).get("title")
            if selected_title:
                variant.setdefault("_selected_identity", []).extend(
                    selected_claim(key, value, "schema.product.name")
                    for key, value in _title_attributes(selected_title, {}).items()
                )
            if grouped:
                selected_fields = {
                    claim["field"] for claim in variant.get("_selected_identity", [])
                }
                if "size" not in selected_fields:
                    variant["attributes"].pop("size", None)
                if "colorway" not in selected_fields:
                    variant["color"] = ""
            if self.source.config.get("page_level_offers") is True:
                status = (
                    str(variant.get("availability", "")).rsplit("/", 1)[-1].lower().replace("_", "")
                )
                if status in {"outofstock", "discontinued", "soldout"}:
                    variant["price"] = None
                variant["attributes"].pop("size", None)
                record["attributes"].pop("size", None)
                variant["color"] = ""
                _discard_size_claims(variant)
                variant["_selected_identity"] = [
                    claim
                    for claim in variant["_selected_identity"]
                    if claim.get("field") != "colorway"
                ]
                variant["availability"] = "unknown"
                variant["_offer_scope"] = "page_quote_only"
        roots = [root for root in soup.select("[id^='product-'].product") if root.select_one("h1")]
        if (
            len(roots) == 1
            and len(record["variants"]) == 1
            and self.source.config.get("page_level_offers") is not True
        ):
            self._simple_woocommerce(record, roots[0])
        elif self.source.config.get("woocommerce_ui") is True:
            raise CrawlError("Missing unique primary WooCommerce purchase details")
        yield record

    @staticmethod
    def _simple_woocommerce(record, root):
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
        record["attributes"].pop("size", None)
        variant["attributes"].pop("size", None)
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
        brand = product.get("brand") or ""
        if isinstance(brand, dict):
            brand = brand.get("name", "")
        if not isinstance(brand, str):
            brand = ""
        model = product.get("model") or ""
        if not isinstance(model, str):
            model = ""
        attributes = _title_attributes(title, _attributes(defaults.get("attributes", {})))
        # Only labeled, single-valued descriptive properties are copied. A
        # table of all offered sizes is never applied to individual variants.
        product_properties = []
        for row in root.select(".woocommerce-product-attributes-item"):
            label = row.select_one("th")
            value = row.select_one("td")
            field = (
                PROPERTY_MAP.get(normalize_text(label.get_text(" ", strip=True))) if label else None
            )
            if field and field != "size" and value:
                attributes.setdefault(field, value.get_text(" ", strip=True))
                product_properties.append(
                    {"label": field, "value": value.get_text(" ", strip=True)}
                )
        attributes.pop("size", None)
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
        variable_fields = {_dimension(key) for key in labels}
        variable_fields.discard(None)
        for field in variable_fields:
            attributes.pop("colorway" if field == "color" else field, None)
        product_facts = [
            claim
            for claim in property_claims(
                product_properties, "woocommerce.product_properties", category="clothing"
            )
            if claim["field"]
            not in variable_fields | {"size", "measurements", "size_range", "colorway"}
        ]
        product_facts.extend(
            selected_claim(key, value, "woocommerce.product_heading")
            for key, value in _title_attributes(title, {}).items()
            if key not in variable_fields
        )
        raw = form.get("data-product_variations")
        try:
            state = json.loads(raw) if raw else None
        except (ValueError, TypeError) as error:
            raise CrawlError("Invalid public clothing variation state") from error
        primary_prices = _primary_prices(root)
        currency = _currency(primary_prices)
        variants = []
        if isinstance(state, list) and state:
            seen = set()
            for row in state:
                if not isinstance(row, dict) or not isinstance(row.get("attributes"), dict):
                    raise CrawlError("Invalid clothing variation record")
                variant_id = str(row.get("variation_id", ""))
                if not re.fullmatch(r"\d+", variant_id) or variant_id in seen:
                    raise CrawlError("Missing or duplicate clothing variation identifier")
                seen.add(variant_id)
                choices = {
                    dimension: labels.get(key, {}).get(str(value), "")
                    for key, value in row["attributes"].items()
                    if value and (dimension := _dimension(key))
                }
                color = choices.get("color", "")
                size = choices.get("size", "")
                selected_facts = schema_claims(row, "woocommerce.variation", category="clothing")
                for dimension, selected in choices.items():
                    if selected:
                        selected_facts.append(
                            selected_claim(
                                "colorway" if dimension == "color" else dimension,
                                selected,
                                f"woocommerce.option.{dimension}",
                            )
                        )
                selected_facts.extend(product_facts)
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
                        "attributes": {"size": size} if size else {},
                        "color": color,
                        "image_url": photo,
                        "price": amount,
                        "currency": "IRT",
                        "price_kind": "cash" if amount else "unknown",
                        "availability": stock,
                        "condition": product.get("itemCondition"),
                        "_option_evidence": row["attributes"],
                        "_selected_identity": selected_facts,
                        "_selected_entity": {
                            "brand": brand,
                            "model": model,
                            "title": title,
                            "source": "woocommerce.product_schema",
                            "unresolved_options": [
                                key
                                for key, value in row["attributes"].items()
                                if value and _dimension(key) is None
                            ],
                        },
                        "_image_evidence": {"source": "merchant_variation", "url": photo},
                        "_price_evidence": {
                            "display_price": row.get("display_price"),
                            "currency": variant_currency,
                        },
                    }
                )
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
            "_retailer_evidence": {"product_id": identifier, "option_labels": labels},
        }
