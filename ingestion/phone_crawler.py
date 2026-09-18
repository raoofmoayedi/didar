"""Conservative phone extraction for merchants discovered on the public web."""

import hashlib
import re

from catalog.profiles import normalize_attributes, normalize_brand, normalize_text

from .crawlers import JSONLDCrawler
from .http import CrawlError


def is_phone_title(value):
    text = normalize_text(value)
    accessory = r"\b(?:case|cover|charger|cable|protector|battery)\b|قاب|کاور|گلس|شارژر|باتری|کابل|محافظ|لوازم جانبی"
    return not re.search(accessory, text) and bool(
        re.search(r"گوشی|تلفن همراه|\b(?:smartphone|mobile phone|cell phone)\b", text)
    )


def phone_title_identity(title, brand=""):
    """Read labelled identity in a phone title, never an unlabelled capacity.

    In particular, a merchant's numeric SKU/MPN is not a handset model. Title
    evidence is retained separately so callers can reject conflicting specs.
    Missing network and package remain unknown; no manufacturer facts are used.
    """
    text = normalize_text(title)
    if not is_phone_title(text):
        return {}
    result = {}
    unit = r"(?:گیگابایت|گیگ|ترابایت|مگابایت|gb|tb|mb)"
    amount = rf"(\d+(?:\.\d+)?)\s*({unit})(?![a-z])"
    labels = {
        "storage_gb": r"(?:ظرفیت(?:\s+حافظه(?:\s+داخلی)?)?|حافظه\s+داخلی|حافظه(?!\s*(?:رم|ram))|storage|rom)",
        "ram_gb": r"(?:حافظه\s*(?:رم|ram)|رم|ram)",
    }
    for key, label in labels.items():
        values = set()
        for match in re.finditer(rf"(?<!\w){label}\s*[:：]?\s*{amount}", text):
            if re.match(r"\s*(?:یا|تا|/|or\b|to\b|[-–])\s*\d", text[match.end() :]):
                raise CrawlError(f"Ambiguous phone title identity: {key}")
            value = match[1] + " " + ("mb" if match[2] == "مگابایت" else match[2])
            values.add(normalize_attributes("phone", {key: value})[key])
        if len(values) > 1:
            raise CrawlError(f"Conflicting phone title identity: {key}")
        if values:
            result[key] = values.pop()

    model = re.search(r"(?:\bمدل|\bmodel)(?:\s*[:：]\s*|\s+)(.+)", text)
    if model:
        model = model[1]
    else:
        # An explicit known brand plus model family is sufficient without مدل.
        # Never interpret arbitrary advertising text or the URL slug as a model.
        families = {
            "samsung": (r"(?:سامسونگ|samsung)", r"(?:galaxy|گلکسی)"),
            "xiaomi": (r"(?:شیائومی|xiaomi)", r"(?:redmi|poco|ردمی|پوکو)"),
            "apple": (r"(?:اپل|apple)", r"(?:iphone|آیفون|ایفون)"),
            "google": (r"(?:گوگل|google)", r"pixel"),
        }
        model = ""
        for expected_brand, (brand_word, family) in families.items():
            if brand and normalize_brand(brand) != expected_brand:
                continue
            found = re.search(rf"(?<!\w){brand_word}\s+({family}\s+.+)", text)
            if found:
                model = found[1]
                break
    if model:
        model = re.split(
            r"\s+(?:(?:تک|دو|سه|یک|2|two|dual|single)[\s-]*سیم\s*کارت|"
            r"(?:dual|single)[\s-]+sim|(?:با\s+)?(?:ظرفیت|حافظه|رم|storage|ram|rom)\b|"
            r"به\s+همراه|همراه\s+با|باندل\b|bundle\b|بسته\s+استاندارد|standard\s+package)",
            model,
            maxsplit=1,
        )[0]
        # Capacity tokens are not model names even when a title omits a label.
        model = re.split(rf"\s+\d+(?:\.\d+)?\s*{unit}\b", model, maxsplit=1)[0]
        aliases = {
            "گلکسی": "galaxy",
            "ردمی": "redmi",
            "پوکو": "poco",
            "آیفون": "iphone",
            "ایفون": "iphone",
            "اولترا": "ultra",
            "پرو": "pro",
            "مکس": "max",
            "پلاس": "plus",
        }
        for original, replacement in aliases.items():
            model = re.sub(r"(?<!\w)" + original + r"(?!\w)", replacement, model)
        model = normalize_text(model).strip(" -،,/:؛")
        if model and len(model) < 150:
            result["model"] = model

    network_text = re.sub(r"(?<![\w.])4\.5g\b", "4g", text)
    networks = set(re.findall(r"(?<![\w.])[2345]g(?!\w)", network_text))
    if len(networks) > 1:
        raise CrawlError("Conflicting phone title identity: network")
    if networks and not re.search(r"بدون|فاقد|عدم|ندارد|\b(?:without|no)\b", text):
        result["network"] = networks.pop()
    if re.search(r"باندل|\bbundle\b|به\s+همراه|همراه\s+با", text):
        result["package"] = "bundle-" + hashlib.sha256(text.encode()).hexdigest()[:16]
    elif re.search(r"بسته\s+استاندارد|\bstandard\s+(?:retail\s+)?package\b", text):
        result["package"] = "standard"
    return result


def title_offer_condition(title):
    """A positive used/open-box claim must not become a new-device offer."""
    text = normalize_text(title)
    for condition, pattern in (
        ("used", r"کارکرده|دست\s*دوم|\b(?:used|pre[ -]?owned)\b"),
        ("refurbished", r"بازسازی\s*شده|ریفربیشد|\brefurbished\b"),
        ("open_box", r"جعبه\s*باز|اپن\s*باکس|\bopen[ -]?box\b"),
    ):
        if re.search(pattern, text):
            return condition
    return ""


class PhoneJSONLDCrawler(JSONLDCrawler):
    parser_version = "phone-jsonld-2"

    def records(self):
        from .merchants import robots_client

        _, self.url_guard = robots_client(self.source)
        self.fetch_concurrency = 2
        yield from super().records()

    def parse_html(self, html, url, defaults=None, mapping=None):
        from .retailers import ATTRIBUTE_LABELS, BRANDS, canonical_model, technical_attributes

        attribute_map = {label: key for key, labels in ATTRIBUTE_LABELS.items() for label in labels}
        attribute_map.update(mapping or {})
        found = False
        for record in super().parse_html(html, url, defaults, attribute_map):
            if not is_phone_title(record.get("title", "")):
                continue
            variants = []
            for variant in record["variants"]:
                title = variant.get("title") or record["title"]
                if not is_phone_title(title):
                    continue
                attrs = {**record.get("attributes", {}), **variant.get("attributes", {})}
                model = variant.get("model") or record.get("model", "")
                brand = variant.get("brand") or record.get("brand", "")
                brand = BRANDS.get(normalize_text(brand), normalize_brand(brand))
                title_identity = phone_title_identity(title, brand)
                title_model = title_identity.pop("model", "")
                product = record.get("_jsonld", {})
                merchant_identifier = (
                    not product.get("model")
                    and str(model).isdigit()
                    and str(model) in {str(product.get("mpn")), str(product.get("sku"))}
                )
                if not model or merchant_identifier:
                    model = title_model
                # Keep unknown package/condition/registration unknown. New shops
                # do not inherit the assumptions of the audited retailer adapters.
                extracted = technical_attributes("phone", attrs, model, title)
                extracted.pop("package", None)
                attrs = {**extracted, **attrs}
                attrs = normalize_attributes("phone", attrs)
                for key, value in title_identity.items():
                    if key in attrs and attrs[key] != value:
                        raise CrawlError(f"Conflicting phone title and structured identity: {key}")
                    attrs[key] = value
                if model and attrs.get("package") == "standard":
                    attrs["source_identity"] = {
                        "adapter": "phone-jsonld",
                        "version": 1,
                        "model_raw": model,
                        "title_evidence": title_identity,
                    }
                condition = title_offer_condition(title)
                if condition:
                    variant["condition"] = condition
                variant.update(
                    category="phone",
                    attributes=attrs,
                    brand=brand,
                    model=canonical_model(model, brand, "phone"),
                )
                variants.append(variant)
            if variants:
                record.update(
                    category="phone",
                    variants=variants,
                    _parser_version=self.parser_version,
                )
                found = True
                yield record
        if not found:
            raise CrawlError("No supported phone Product/Offer data on this page")
