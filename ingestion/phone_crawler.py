"""Conservative phone extraction for merchants discovered on the public web."""

import re
from urllib.parse import unquote, urlsplit

from catalog.colors import normalize_color
from catalog.profiles import normalize_attributes, normalize_brand, normalize_text

from .crawlers import JSONLDCrawler
from .digital_evidence import network_is_negated
from .http import CrawlError
from .retailer_claims import explicit_package


def is_product_listing_url(url):
    """Known taxonomy paths are listings even when their anchor says 'phone'."""
    path = unquote(urlsplit(url).path).lower()
    return bool(re.search(r"/(?:product-category|product-tag)(?:/|$)", path))


def is_phone_title(value):
    text = normalize_text(value)
    accessory = r"\b(?:case|cover|charger|cable|protector|battery)\b|قاب|کاور|گلس|شارژر|باتری|کابل|محافظ|لوازم جانبی"
    return not re.search(accessory, text) and bool(
        re.search(r"گوشی|تلفن همراه|\b(?:smartphone|mobile phone|cell phone)\b", text)
    )


def phone_title_identity(title, brand="", *, preserve_conflicts=False):
    """Read labelled identity in a phone title, never an unlabelled capacity.

    In particular, a merchant's numeric SKU/MPN is not a handset model. Title
    evidence is retained separately so callers can reject conflicting specs.
    Missing network and package remain unknown; no manufacturer facts are used.
    Retailer adapters that retain field evidence can preserve disputed fields
    without losing the observed listing.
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
    # A merchant may append the English description to a Persian title. In
    # "256GB Storage 8GB RAM", Storage labels the preceding amount.
    size = rf"\d+(?:\.\d+)?\s*{unit}(?![a-z])"
    suffix_pair = re.compile(
        rf"(?<!\w)({size})\s+(storage|rom|ram)\s+({size})\s+(storage|rom|ram)\b"
    )
    prefix_label = re.compile(rf"(?<!\w)(?:{'|'.join(labels.values())})\s*[:：]?\s*$")

    def prefix_pair(match):
        if prefix_label.search(text[: match.start()]):
            return match[0]
        return f"{match[2]} {match[1]} {match[4]} {match[3]}"

    capacity_text = suffix_pair.sub(prefix_pair, text)
    for key, label in labels.items():
        values = set()
        ambiguous = False
        for match in re.finditer(rf"(?<!\w){label}\s*[:：]?\s*{amount}", capacity_text):
            if re.match(r"\s*(?:یا|تا|/|or\b|to\b|[-–])\s*\d", capacity_text[match.end() :]):
                ambiguous = True
                break
            value = match[1] + " " + ("mb" if match[2] == "مگابایت" else match[2])
            values.add(normalize_attributes("phone", {key: value})[key])
        if ambiguous or len(values) > 1:
            if not preserve_conflicts:
                reason = "Ambiguous" if ambiguous else "Conflicting"
                raise CrawlError(f"{reason} phone title identity: {key}")
            result.setdefault("identity_conflicts", []).append(key)
        elif values:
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
        from .retailers import strip_labeled_color_suffix

        model = strip_labeled_color_suffix(model)
        model = re.split(
            r"\s+(?:(?:تک|دو|سه|یک|2|two|dual|single)[\s-]*سیم\s*کارت|"
            r"(?:dual|single)[\s-]+sim|(?:با\s+)?(?:ظرفیت|حافظه|رم|storage|ram|rom)\b|"
            r"به\s+همراه|همراه\s+با|باندل\b|bundle\b|بسته\s+استاندارد|standard\s+package|"
            r"رجیستر\s*(?:ن?شده)|(?:با|بدون)\s+رجیستری|(?:unregistered|registered|not\s+registered)\b|"
            r"نات\s*اکتیو|اکتیو\s*(?:ن?شده)|not[- ]active|unactivated|پارت\s*نامبر|part\s+number|ریجن\b|region\b)",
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
        if not preserve_conflicts:
            raise CrawlError("Conflicting phone title identity: network")
        result.setdefault("identity_conflicts", []).append("network")
    elif networks and not network_is_negated(text):
        result["network"] = networks.pop()
    package, _ = explicit_package({}, title, "")
    if package:
        result["package"] = package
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
    parser_version = "phone-jsonld-6"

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
                brand = variant.get("brand") or record.get("brand", "")
                brand = BRANDS.get(normalize_text(brand), normalize_brand(brand))
                title_identity = phone_title_identity(title, brand)
                title_model = title_identity.pop("model", "")
                model_evidence = variant.get("_model_evidence", {})
                explicit_model = (
                    model_evidence.get("value", "")
                    if model_evidence.get("kind") == "schema_model"
                    else ""
                )
                # A merchant MPN/SKU, including an alphanumeric child identifier,
                # is not proof of a handset model. Keep that raw evidence without
                # promoting it into the canonical technical identity.
                model = explicit_model or title_model
                normalized_model = canonical_model(model, brand, "phone")
                normalized_title_model = canonical_model(title_model, brand, "phone")
                model_conflict = bool(
                    explicit_model
                    and normalized_title_model
                    and normalized_model != normalized_title_model
                )
                # Keep unknown package/condition/registration unknown. New shops
                # do not inherit the assumptions of the audited retailer adapters.
                extraction_evidence = {}
                extracted = technical_attributes(
                    "phone", attrs, model, title, evidence=extraction_evidence
                )
                extracted.pop("package", None)
                conflicts = set(attrs.get("identity_conflicts", [])) | set(
                    extracted.get("identity_conflicts", [])
                )
                if model_conflict:
                    # Different model strings may be aliases, but that requires
                    # evidence/review; this parser does not assert equivalence.
                    conflicts.add("model")
                package_evidence = extraction_evidence.get("package", {})
                if package_evidence.get("status") in {"ambiguous", "conflict"}:
                    conflicts.add("package")
                negative_network = bool(
                    re.search(r"(?<![\w.])[2345]g(?!\w)", normalize_text(title))
                    and network_is_negated(title)
                )
                if negative_network:
                    # The title parser deliberately withholds a negated claim;
                    # do not let a lower-level helper silently add it back.
                    extracted.pop("network", None)
                    if attrs.get("network") or (
                        explicit_model
                        and re.search(r"(?<![\w.])[2345]g(?!\w)", normalize_text(explicit_model))
                    ):
                        conflicts.add("network")
                attrs = {**extracted, **attrs}
                attrs = normalize_attributes("phone", attrs)
                for key, value in title_identity.items():
                    if key in conflicts:
                        continue
                    if key in attrs and attrs[key] != value:
                        raise CrawlError(f"Conflicting phone title and structured identity: {key}")
                    attrs[key] = value
                if conflicts:
                    for key in conflicts:
                        attrs.pop(key, None)
                    attrs["identity_conflicts"] = sorted(conflicts)
                if model and attrs.get("package") == "standard":
                    attrs["source_identity"] = {
                        "adapter": "phone-jsonld",
                        "version": 1,
                        "model_raw": model,
                        "model_source": "schema_model" if explicit_model else "title",
                        "title_model": normalized_title_model,
                        "title_evidence": title_identity,
                    }
                condition = title_offer_condition(title)
                if condition:
                    variant["condition"] = condition
                # The generic parser only establishes a color from selected
                # source evidence. Model-title processing must not invent one.
                variant["color"] = normalize_color(variant.get("color"))
                if not variant["color"]:
                    variant.pop("_image_color_confirmed", None)
                selected_facts = list(variant.get("_selected_identity", []))
                for key, value in title_identity.items():
                    if key not in conflicts and attrs.get(key) == value:
                        selected_facts.append(
                            {
                                "field": key,
                                "value": value,
                                "raw": title,
                                "source": "phone.selected_title",
                            }
                        )
                if selected_facts:
                    variant["_selected_identity"] = selected_facts
                if normalized_model and not model_conflict and variant.get("_selected_entity"):
                    entity = dict(variant["_selected_entity"])
                    entity.update(
                        model=normalized_model,
                        model_source="schema_model" if explicit_model else "title",
                    )
                    variant["_selected_entity"] = entity
                variant.update(
                    category="phone",
                    attributes=attrs,
                    brand=brand,
                    model=normalized_model,
                    _phone_identity_evidence={
                        "schema_model": explicit_model,
                        "title_model": title_model,
                        "title_attributes": title_identity,
                        "package": package_evidence,
                    },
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
