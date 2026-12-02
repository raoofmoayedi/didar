"""Retailer-specific public-page adapters. Never execute embedded JavaScript.

Both retailers currently label toman amounts IRR in some JSON-LD. These adapters
use the same explicit product/offer state that renders the public toman UI.
"""

import json
import re
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from catalog.colors import COLOR_ALIASES
from catalog.profiles import (
    PROFILES,
    UNKNOWN,
    normalize_attributes,
    normalize_brand,
    normalize_text,
)

from .approved_identity_mapping import approved_identity_claims
from .crawlers import JSONLDCrawler, _color_evidence, _color_observation
from .digital_evidence import (
    digital_property_claims,
    digital_text_claims,
    digital_typed_fields,
    network_is_negated,
    network_standard,
    reconcile_digital_claims,
)
from .discovery import RobotsPolicy
from .http import CrawlError, SafeHTTPClient
from .identity_evidence import (
    PUBLIC_IDENTITY_SCOPE,
    labelled_text_rows,
    property_claims,
    schema_claims,
    title_claims,
)
from .property_evidence import extract_property_attributes
from .public_product_evidence import bounded_property_rows
from .retailer_claims import (
    choose_farnaa_product,
    explicit_package,
    offer_conditions,
    product_schema,
    stock_claim,
)

BRANDS = {
    "انکر": "anker",
    "اچ پی": "hp",
    "ام اس آی": "msi",
    "ایسر": "acer",
    "دل": "dell",
    "نینتندو": "nintendo",
    "مایکروسافت": "microsoft",
    "هایلو": "haylou",
    "کیو سی وای": "qcy",
    "تی پی لینک": "tp-link",
    "دی لینک": "d-link",
    "هواوی": "huawei",
    "آنر": "honor",
    "ناتینگ": "nothing",
    "جی بی ال": "jbl",
    "ایمیکی": "imiki",
}
ATTRIBUTE_LABELS = {
    "storage_gb": ["حافظه داخلی", "ظرفیت حافظه داخلی", "ظرفیت حافظه", "ظرفیت ssd"],
    "ram_gb": ["حافظه ram", "حافظه رم", "ظرفیت رم", "ظرفیت حافظه رم", "ظرفیت حافظه ram"],
    "screen_inches": [
        "سایز صفحه نمایش",
        "اندازه صفحه نمایش",
        "سایز نمایشگر",
        "سایز صفحه",
        "اندازه نمایشگر",
        "ابعاد نمایشگر",
    ],
    "refresh_hz": [
        "نرخ تازه سازی",
        "نرخ بروزرسانی",
        "نرخ به روز رسانی",
        "نرخ به روزرسانی",
        "نرخ تازه سازی تصویر",
        "نرخ نوسازی",
    ],
    "cpu": ["نوع پردازنده - cpu", "مدل پردازنده", "مدل پردازنده مرکزی"],
    "gpu": [
        "پردازنده گرافیکی - gpu",
        "مدل پردازنده گرافیکی",
        "پردازنده گرافیکی",
        "مدل کارت گرافیک",
    ],
    "resolution": ["رزولوشن", "رزولوشن صفحه نمایش", "وضوح تصویر"],
    "panel": ["نوع پنل", "پنل", "تکنولوژی پنل", "تکنولوژی صفحه نمایش"],
    "case_mm": ["اندازه قاب", "قطر قاب", "سایز قاب", "سایز ساعت"],
    "network_standard": ["استاندارد بی سیم", "استاندارد شبکه بی سیم", "استانداردهای بی سیم"],
}


def clean(value):
    return (
        BeautifulSoup(str(value or ""), "html.parser")
        .get_text(" ", strip=True)
        .replace("\\n", " ")
        .strip()
    )


def _selected_description(variant, category, value, source):
    """Retain text only from the selected offer or its unambiguous product."""
    from .identity_evidence import description_claims

    if not isinstance(value, str) or not value.strip() or len(value) > 12000:
        return
    # Preserve line boundaries for the labelled-value parser and exact quotes.
    body = BeautifulSoup(value, "html.parser").get_text("\n", strip=True)
    if not body or len(body) > 4000:
        return
    variant.setdefault("_selected_text", []).append({"source": source, "text": body})
    claims = description_claims(category, body, source)
    if claims:
        variant.setdefault("_selected_identity", []).extend(claims)


def _selected_offer_properties(offer, source):
    rows = offer.get("additionalProperty", [])
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return []
    result = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        label = row.get("name") or row.get("propertyID")
        value = row.get("value")
        if isinstance(label, str) and value is not None:
            result.append(
                {"label": label, "value": value, "source": f"{source}.additionalProperty[{index}]"}
            )
    return bounded_property_rows(result)


def image_url(base, value):
    if not value:
        return ""
    parts = urlsplit(urljoin(base, value))
    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            quote(parts.path, safe="/%:@-._~!$&'()*+,;="),
            quote(parts.query, safe="=&%:@/?-._~!$'()*+,;"),
            "",
        )
    )


def _marketplace_color_observation(raw, source):
    """A marketplace option is a color only when its own label is unambiguous."""
    label = raw.get("value", raw.get("name")) if isinstance(raw, dict) else raw
    code = normalize_text(raw.get("code")) if isinstance(raw, dict) else ""
    text = normalize_text(label) if isinstance(label, str) else ""
    # A list of alternatives is not an observed selection. An actual compound
    # colorway label (e.g. black-blue) is kept intact when the row selects it.
    competing = bool(re.search(r"[,،;؛|]|(?<!\w)(?:یا|or)(?!\w)", text))
    return {
        **_color_observation(label, source),
        "raw_option": raw,
        "code": code,
        "ambiguous": competing or isinstance(label, (list, dict)),
    }


def _selected_color(*observations):
    evidence = _color_evidence(list(observations))
    codes = {row["code"] for row in observations if row["code"] and row["normalized"]}
    status = (
        "conflict"
        if evidence["status"] == "conflict" or len(codes) > 1
        else "ambiguous"
        if any(row["ambiguous"] for row in observations)
        else evidence["status"]
    )
    return {
        **evidence,
        "status": status,
        "value": evidence["value"] if status == "observed" else "",
        "code": next(iter(codes), "") if status == "observed" else "",
        "observations": list(observations),
    }


def _option_photo(base, raw):
    if not isinstance(raw, str) or not raw.strip():
        return ""
    try:
        photo = image_url(base, raw)
        parts = urlsplit(photo)
    except ValueError:
        return ""
    return (
        photo
        if parts.scheme in {"http", "https"}
        and parts.hostname
        and not (parts.username or parts.password)
        else ""
    )


def _option_id(raw):
    return (
        str(raw)
        if raw is not None and isinstance(raw, (str, int)) and not isinstance(raw, bool)
        else ""
    )


def strip_labeled_color_suffix(value):
    """Remove only an explicit color label from a digital model description."""
    aliases = "|".join(re.escape(alias) for names in COLOR_ALIASES.values() for alias in names)
    return re.split(
        rf"\s+(?:رنگ(?=\s|[:：])|colou?r(?=\s*[:：])|colou?r(?=\s+(?:{aliases})(?!\w)))",
        value,
        maxsplit=1,
    )[0]


def canonical_model(raw, brand, category):
    value = normalize_text(clean(raw))
    brand = normalize_brand(brand)
    if value.startswith(brand + " "):
        value = value[len(brand) :].strip()
    # Preserve model/edition/network identifiers; capacities live in attributes.
    value = re.sub(r"\b\d+\s*/\s*\d+\s*(?:gb|tb)\b", " ", value)
    value = re.sub(r"\b\d+\s*(?:gb|tb)\b", " ", value)
    value = re.sub(
        r"\b(?:and|ram|storage|capacity|mobile phone|smartphone|dual sim|dual-sim)\b", " ", value
    )
    value = re.sub(r"\s*[-–]\s*(?:vietnam|india|china)\s*$", "", value)
    value = re.sub(r"\b(?:vietnam|india|china)\s*$", "", value)
    # A labeled appearance at the end of a seller title is an option, not a
    # technical model identifier. Never strip unlabeled manufacturer editions.
    if category != "clothing":
        value = strip_labeled_color_suffix(value)
    if category == "phone" and brand == "apple" and re.match(r"iphone \d", value):
        # Apple listings sometimes place sale terms and a regional suffix in
        # the retailer's model field. Keep the suffix and device edition.
        value = re.sub(
            r"\s+(?:[-–]\s*)?(?:(?:not[ -]+)?(?:active|registered)|unregistered|"
            r"part\s+number)(?!\w)(?:\s*[:：])?",
            " ",
            value,
        )
        value = re.sub(r"(?<=\s)([a-z]{1,2})\s*/\s*a(?!\w)", r"\1a", value)
    if category != "phone":
        value = re.sub(
            r"\b(?:(?:true )?(?:wireless |bluetooth )?earbuds?|headphones?|earphones?|smart ?watch|laptop|tablet|monitor|television)\s*$",
            "",
            value,
        )
    return normalize_text(value).strip(" ,-/")[:150]


def explicit_title_model(title):
    """Only a model explicitly introduced by the retailer's 'model' label."""
    match = re.search(r"مدل\s+(.+)", clean(title))
    if not match:
        return ""
    return re.split(r"\s+(?:ظرفیت|حافظه|رم|سایز|اندازه|رنگ)(?:\s*[:：]\s*|\s+)", match[1])[
        0
    ].strip()


def technical_attributes(category, properties, raw_model, title, *, evidence=None):
    rows = (
        [{"label": k, "value": v, "source": "properties"} for k, v in properties.items()]
        if isinstance(properties, dict)
        else properties
    )
    props = {}
    for row in rows:
        key = normalize_text(clean(row["label"]))
        props[key] = " | ".join(filter(None, [props.get(key), clean(row.get("value"))]))
    attrs, field_evidence = extract_property_attributes(category, rows, ATTRIBUTE_LABELS)
    if evidence is not None:
        evidence.update(field_evidence)
    text = normalize_text(raw_model + " " + title)
    if category == "television" and "screen_inches" not in attrs:
        size = re.search(r"\b(\d{2,3})\s*(?:inch|اینچ)\b", text)
        if size:
            attrs["screen_inches"] = int(size[1])
    if category == "phone":
        network_labels = {
            "network",
            "شبکه اینترنت",
            "شبکه های ارتباطی",
            "شبکه ارتباطی",
            "شبکه های مخابراتی قابل پشتیبانی",
        }

        def network_claim(value, *, specification=False):
            if specification:
                return network_standard(value) or "", network_is_negated(value)
            value = re.sub(r"(?<![\w.])4\.5g\b", "4g", value)
            values = set(re.findall(r"(?<![\w.])[2345]g\b", value))
            if not values:
                return "", False
            if network_is_negated(value):
                return "", True
            if len(values) > 1 and not specification:
                return "", True
            return max(values), False  # Explicit list of supported generations.

        claims = [("title", title, False), ("model", raw_model, False)] + [
            (row.get("source", "properties") + ":" + str(row["label"]), row.get("value"), True)
            for row in rows
            if normalize_text(clean(row["label"])) in network_labels
        ]
        observations, values, ambiguous = [], set(), False
        for source, raw, is_spec in claims:
            value, uncertain = network_claim(normalize_text(clean(raw)), specification=is_spec)
            if value or uncertain:
                observations.append({"source": source, "raw": raw, "normalized": value or None})
            if value:
                values.add(value)
            ambiguous = ambiguous or uncertain
        status = (
            "conflict"
            if len(values) > 1
            else "ambiguous"
            if ambiguous
            else "observed"
            if values
            else "missing"
        )
        if status == "observed":
            attrs["network"] = next(iter(values))
        elif status in {"conflict", "ambiguous"}:
            attrs.setdefault("identity_conflicts", []).append("network")
        if evidence is not None:
            evidence["network"] = {"status": status, "observations": observations}
            if status == "observed":
                evidence["network"]["value"] = attrs["network"]
    if category in {"tablet", "watch"}:
        sim = next(
            (
                normalize_text(v)
                for k, v in props.items()
                if k
                in {
                    "پشتیبانی از سیم کارت",
                    "قابلیت نصب سیم کارت",
                    "سیم کارت",
                    "قابلیت پشتیبانی از سیم کارت",
                }
            ),
            "",
        )
        mobile_network = " ".join(
            normalize_text(v)
            for k, v in props.items()
            if k
            in {
                "شبکه اینترنت",
                "شبکه های ارتباطی",
                "شبکه ارتباطی",
                "شبکه های مخابراتی قابل پشتیبانی",
            }
        )
        cellular_spec = bool(re.search(r"\b(?:cellular|lte|4g|5g)\b", mobile_network))
        no_sim = bool(re.match(r"^ندارد(?:$|[\s،,/-])", sim))
        wifi_model = category == "tablet" and bool(re.search(r"wi.?fi|وای.?فای", text))
        yes_sim = bool(re.match(r"^دارد(?:$|[\s،,/-])", sim))
        if re.search(r"\b(?:cellular|lte|4g|5g)\b", text + " " + mobile_network) or re.match(
            r"^دارد(?:$|[\s،,/-])", sim
        ):
            attrs["connectivity"] = "cellular"
        elif re.search(r"wi.?fi|وای.?فای", text):
            attrs["connectivity"] = "wifi"
        elif category == "watch" and "gps" in text:
            attrs["connectivity"] = "gps"
        elif category == "tablet" and re.match(r"^ندارد(?:$|[\s،,/-])", sim):
            attrs["connectivity"] = "wifi"
        if category == "watch":
            size = re.search(r"\b(\d{2}(?:\.\d+)?)\s*(?:mm|میلی\s*متری?)\b", text)
            if size:
                attrs.setdefault("case_mm", float(size[1]))
        if (no_sim and cellular_spec) or (wifi_model and (yes_sim or cellular_spec)):
            attrs.pop("connectivity", None)
            attrs.setdefault("identity_conflicts", []).append("connectivity")
    if category in {"audio", "tablet", "watch"}:
        field = "connection" if category == "audio" else "connectivity"
        claims = reconcile_digital_claims(
            [
                *digital_property_claims(category, rows, "properties"),
                *digital_text_claims(category, title, "title"),
                *digital_text_claims(category, raw_model, "model"),
            ]
        )
        selected = [claim for claim in claims if claim["field"] == field]
        observed = {claim["value"] for claim in selected}
        if len(observed) == 1 and field not in attrs.get("identity_conflicts", []):
            attrs[field] = next(iter(observed))
        elif len(observed) > 1:
            attrs.pop(field, None)
            attrs.setdefault("identity_conflicts", []).append(field)
        elif not observed:
            attrs.pop(field, None)
        if evidence is not None:
            evidence[field] = {
                "status": "conflict"
                if field in attrs.get("identity_conflicts", [])
                else "observed"
                if field in attrs
                else "missing",
                "observations": [
                    {"source": claim["source"], "raw": claim["raw"], "normalized": claim["value"]}
                    for claim in selected
                ],
            }
            if field in attrs:
                evidence[field]["value"] = attrs[field]
    if category == "console":
        if re.search(r"digital|دیجیتال", text):
            attrs["edition"] = "digital"
        elif re.search(r"disc|دیسک", text):
            attrs["edition"] = "disc"
        storage = next(
            (
                normalize_text(v)
                for k, v in props.items()
                if k in {"ظرفیت هارد دیسک", "حافظه ذخیره سازی"}
            ),
            "",
        )
        found = re.search(r"(\d+(?:\.\d+)?)\s*(ترابایت|گیگابایت|tb|gb)\b", storage)
        if found:
            attrs.update(normalize_attributes(category, {"storage_gb": found[0]}))
    package, package_evidence = explicit_package(rows, title, raw_model)
    if package:
        attrs["package"] = package
    if evidence is not None:
        evidence["package"] = package_evidence
    if attrs.get("identity_conflicts"):
        attrs["identity_conflicts"] = sorted(set(attrs["identity_conflicts"]))
    return attrs


class RetailerCrawler(JSONLDCrawler):
    host = ""

    def records(self):
        if urlsplit(self.source.base_url).hostname != self.host:
            raise CrawlError("Retailer adapter does not match its configured merchant host")
        client = SafeHTTPClient(self.source)
        try:
            policy = RobotsPolicy(
                client.get(
                    urljoin(self.source.base_url, "/robots.txt"), content_types=("text/plain",)
                )
            )
        except CrawlError as error:
            if getattr(error, "status_code", None) not in {404, 410}:
                raise
            policy = RobotsPolicy("")

        def guard(url):
            if not policy.allows(url):
                raise CrawlError("robots.txt disallows this URL")

        self.url_guard = guard
        self.fetch_concurrency = 2
        yield from super().records()

    def record(
        self,
        *,
        url,
        external_id,
        title,
        brand,
        model,
        category,
        properties,
        image,
        variants,
        evidence,
        shared_color_entity=False,
    ):
        brand = BRANDS.get(normalize_text(brand), normalize_brand(brand))
        fields = {}
        attributes = technical_attributes(category, properties, model, title, evidence=fields)
        normalized_model = canonical_model(model, brand, category)
        if category == "phone":
            from .phone_crawler import phone_title_identity

            title_identity = phone_title_identity(title, brand, preserve_conflicts=True)
            title_model = canonical_model(title_identity.pop("model", ""), brand, category)
            title_conflicts = title_identity.pop("identity_conflicts", [])
            for key in title_conflicts:
                attributes.pop(key, None)
                conflicts = attributes.setdefault("identity_conflicts", [])
                if key not in conflicts:
                    conflicts.append(key)
                field = fields.setdefault(key, {"observations": []})
                field["status"] = "conflict"
                field.pop("value", None)
                if not any(row["source"] == "title" for row in field["observations"]):
                    field["observations"].append(
                        {"source": "title", "raw": title, "normalized": None}
                    )
            for key in ("storage_gb", "ram_gb", "network"):
                if key not in title_identity or key in attributes.get("identity_conflicts", []):
                    continue
                if key in attributes and attributes[key] != title_identity[key]:
                    attributes.pop(key)
                    attributes.setdefault("identity_conflicts", []).append(key)
                    fields[key]["status"] = "conflict"
                    fields[key].pop("value", None)
                else:
                    attributes[key] = title_identity[key]
                    fields.setdefault(key, {"observations": []}).update(
                        status="observed", value=title_identity[key]
                    )
                fields[key]["observations"].append(
                    {"source": "title", "raw": title, "normalized": title_identity[key]}
                )
            if not normalized_model:
                normalized_model = title_model
            elif title_model and normalized_model == (
                title_model + " " + str(attributes.get("storage_gb", ""))
            ):
                # Some subtitles omit GB after the storage value; the labelled
                # title must independently corroborate that exact model prefix.
                normalized_model = title_model
            if normalized_model and title_model and normalized_model != title_model:
                attributes.setdefault("identity_conflicts", []).append("model")
            evidence["phone_title_identity"] = {"model": title_model, **title_identity}
            if title_conflicts:
                evidence["phone_title_identity"]["identity_conflicts"] = title_conflicts
        if category == "laptop" and attributes.get("gpu"):
            title_gpu = re.search(
                r"\b(?:rtx\s*)?([2345]\d{3})\s*(ti|super)\b", normalize_text(title)
            )
            spec_gpu = re.search(r"\brtx\s*([2345]\d{3})\s*(ti|super)?\b", attributes["gpu"])
            if title_gpu and spec_gpu and title_gpu.groups() != spec_gpu.groups():
                attributes.pop("gpu")
                attributes.setdefault("identity_conflicts", []).append("gpu")
        fields["model"] = {
            "status": "conflict"
            if "model" in attributes.get("identity_conflicts", [])
            else "observed"
            if normalized_model
            else "missing",
            "observations": [{"source": "model", "raw": model}, {"source": "title", "raw": title}],
        }
        if fields["model"]["status"] == "observed":
            fields["model"]["value"] = normalized_model
        evidence["field_evidence"] = fields
        evidence["extraction_policy"] = "source-claims-v1"
        attributes["source_identity"] = {
            "adapter": self.source.adapter,
            "model_raw": model,
            "version": 1,
        }
        product_facts = [
            claim
            for claim in property_claims(properties, "retailer.properties", category=category)
            if claim["field"] not in PROFILES[category]["identity"]
            or claim["field"] in digital_typed_fields(category)
        ] + title_claims(category, title, "retailer.product_title")
        for key, field in fields.items():
            if field.get("status") != "observed" or key not in attributes:
                continue
            for observation in field.get("observations", []):
                product_facts.append(
                    {
                        "field": key,
                        "source": observation.get("source", "retailer.properties"),
                        "raw": observation.get("raw"),
                        "value": attributes[key],
                    }
                )
        if len(variants) != 1:
            # A page with several selected options may advertise a default
            # GTIN, part number, commercial package or service status belonging
            # to only one option. Never certify those from a parent product.
            option_fields = {
                "gtin",
                "part_number",
                "registration",
                "activation",
                "package",
                "package_signature",
                "pack_count",
            }
            product_facts = [fact for fact in product_facts if fact["field"] not in option_fields]
            for field in option_fields:
                attributes.pop(field, None)
        for variant in variants:
            selected_facts = [*variant.get("_selected_identity", []), *product_facts]
            # An explicit offer is always its own scope. Page-wide retailer
            # properties can describe one SKU only on a singleton listing.
            selected_properties = list(variant.get("_selected_properties", []))
            if variant["external_id"] != "unavailable" and (
                len(variants) == 1
                or (
                    shared_color_entity
                    and variant.get("_color_evidence", {}).get("status") == "observed"
                )
            ):
                if (
                    brand not in UNKNOWN
                    and normalized_model not in UNKNOWN
                    and not attributes.get("identity_conflicts")
                    and canonical_model(evidence.get("model"), brand, category) == normalized_model
                ):
                    variant.setdefault(
                        "_selected_entity",
                        {
                            "brand": brand,
                            "model": normalized_model,
                            "source": evidence.get("model_source", "retailer.product"),
                            **({"scope": "product_color_options"} if len(variants) > 1 else {}),
                        },
                    )
            if len(variants) == 1 and variant["external_id"] != "unavailable":
                rows = (
                    [{"label": label, "value": value} for label, value in properties.items()]
                    if isinstance(properties, dict)
                    else properties
                )
                selected_properties.extend(
                    {
                        "label": row["label"],
                        "raw_label": row.get("raw_label", row["label"]),
                        "value": row.get("value"),
                        "source": row.get("source") or f"retailer.properties.{row['label']}",
                    }
                    for row in rows or []
                    if isinstance(row, dict) and isinstance(row.get("label"), str)
                )
            selected_properties = bounded_property_rows(selected_properties)
            if selected_properties:
                variant["_selected_properties"] = selected_properties
            selected_facts.extend(
                approved_identity_claims(
                    category,
                    selected_properties
                    + [
                        row
                        for excerpt in variant.get("_selected_text", [])
                        for row in labelled_text_rows(excerpt["text"], excerpt["source"])
                    ],
                    self.source.config,
                    "retailer.selected",
                )
            )
            if selected_facts:
                variant["_selected_identity"] = selected_facts
        return {
            "external_id": str(external_id),
            "url": url,
            "title": title,
            "brand": brand,
            "model": normalized_model,
            "category": category,
            "attributes": attributes,
            "image_url": image_url(url, image),
            "variants": variants,
            "_parser_version": self.parser_version,
            "_identity_source_scope": PUBLIC_IDENTITY_SCOPE,
            "_variants_complete": True,
            "_retailer_evidence": evidence,
        }


class TechnolifeCrawler(RetailerCrawler):
    host = "www.technolife.com"
    parser_version = "technolife-10"

    @staticmethod
    def product_properties(data):
        """The same label can describe a different component in another section."""
        properties = []
        for gi, group in enumerate(data.get("configurations_component") or []):
            heading = normalize_text(group.get("title"))
            rows = group.get("info") or []
            series = {
                normalize_text(row.get("value"))
                for row in rows
                if normalize_text(row.get("item")) == "سری پردازنده مرکزی"
            }
            for ri, row in enumerate(rows):
                if not row.get("item"):
                    continue
                label, value = row["item"], row.get("value")
                normalized_label = normalize_text(label)
                normalized_value = normalize_text(value)
                if normalized_label == "مدل پردازنده" and "پردازنده گرافیکی" in heading:
                    label = "مدل پردازنده گرافیکی"
                elif (
                    normalized_label in {"مدل پردازنده", "مدل پردازنده مرکزی"}
                    and "پردازنده مرکزی" in heading
                ):
                    label = "مدل پردازنده مرکزی"
                    if len(series) == 1 and re.fullmatch(r"\d{3,5}[a-z]{1,3}", normalized_value):
                        family = next(iter(series))
                        if re.fullmatch(r"core (?:ultra )?(?:i[3579]|[3579])|ryzen [3579]", family):
                            value = f"{family} {normalized_value}"
                if normalized_label in {"نوع صفحه نمایش", "نوع پنل"} and normalized_value in {
                    "تخت",
                    "خمیده",
                    "منحنی",
                    "flat",
                    "curved",
                }:
                    label = "screen_shape"
                properties.append(
                    {
                        "label": label,
                        "value": value,
                        "raw_label": row["item"],
                        "raw_value": row.get("value"),
                        "group": group.get("title"),
                        "source": f"state.configurations[{gi}].info[{ri}]",
                    }
                )
        existing = {normalize_text(row["raw_label"]) for row in properties}
        for index, entry in enumerate(data["product_info"].get("sample_configurations") or []):
            for row in labelled_text_rows(
                entry, f"state.product_info.sample_configurations[{index}]"
            ):
                label = normalize_text(row["label"])
                if label not in existing and label not in {"مدل پردازنده", "نوع صفحه نمایش"}:
                    properties.append(row)
        return properties

    @staticmethod
    def shared_color_entity(info, groups, url):
        """A verified product page may select sellers by color only."""
        code = str(info["code"]).removeprefix("TLP-")
        group_type = info.get("image_group_attribute_type")
        if (
            not re.fullmatch(r"\d+", code)
            or not re.match(rf"^/product-{code}(?:/|$)", urlsplit(url).path)
            or info.get("show_color") is not True
            or not isinstance(group_type, dict)
            or normalize_text(group_type.get("display_title")) not in {"رنگ", "color", "colour"}
            or not groups
        ):
            return False
        for group in groups:
            if set(group) - {"color", "seller_items", "cluster_seller_items"}:
                return False
            color = _marketplace_color_observation(
                group.get("color"), "seller_items_component.color"
            )
            if not color["normalized"] or color["ambiguous"]:
                return False
            if any(
                any(
                    offer.get(key)
                    for key in (
                        "model",
                        "brand",
                        "product_id",
                        "product_code",
                        "variant",
                        "variation",
                        "attributes",
                        "sku",
                    )
                )
                for offer in group["seller_items"]
            ):
                return False
        return True

    @staticmethod
    def product_image(soup, info, url):
        """Select the displayed product hero, not the first gallery detail shot."""
        main = (info.get("main_image") or {}).get("image")
        colors = [(item.get("image") or {}).get("image") for item in info.get("color_items") or []]
        gallery = [
            item.get("image") for item in info.get("sub_images") or [] if not item.get("video_src")
        ]
        candidates = [image_url(url, value) for value in [main, *colors, *gallery] if value]
        # Membership prevents banners, recommendations and social logos being selected.
        for img in soup.select('img[loading="eager"][src]'):
            width = str(img.get("width", ""))
            height = str(img.get("height", ""))
            candidate = image_url(url, img["src"])
            if (
                width.isdigit()
                and height.isdigit()
                and min(int(width), int(height)) >= 250
                and candidate in candidates
            ):
                return candidate, "displayed_product_hero"
        meta = soup.select_one('meta[property="og:image"][content]')
        if meta:
            candidate = image_url(url, meta["content"])
            if candidate in candidates:
                return candidate, "product_og_image"
        return next(iter(candidates), ""), "product_state"

    def parse_html(self, html, url, defaults=None, mapping=None):
        defaults = defaults or {}
        soup = BeautifulSoup(html, "html.parser")
        script = soup.select_one("script#__NEXT_DATA__")
        if script is None:
            raise CrawlError("Technolife product state is missing")
        state = json.loads(script.string or script.get_text())
        queries = state["props"]["pageProps"]["dehydratedState"]["queries"]
        data = next(
            (
                item["state"]["data"]
                for item in queries
                if isinstance(item.get("state", {}).get("data"), dict)
                and "product_info" in item["state"]["data"]
            ),
            None,
        )
        if data is None or not data.get("product_info"):
            raise CrawlError("Technolife product info is missing")
        info = data["product_info"]
        groups = data.get("seller_items_component")
        if not isinstance(groups, list):
            raise CrawlError(
                "Technolife seller state is missing or invalid; availability is unverified"
            )
        properties = self.product_properties(data)
        local_codes = {
            normalize_text(info["code"]),
            normalize_text(str(info["code"]).removeprefix("TLP-")),
        }
        for row in properties:
            if (
                normalize_text(row["label"])
                in {
                    "part_number",
                    "part number",
                    "mpn",
                    "پارت نامبر",
                    "شماره قطعه",
                    "manufacturer part number",
                }
                and normalize_text(row["value"]) in local_codes
            ):
                row["label"] = "merchant_item_code"
        image, image_selection = self.product_image(soup, info, url)
        color_images = {}
        photo_roles = {}
        for item in info.get("color_items") or []:
            observation = _marketplace_color_observation(
                item.get("color"), "product_info.color_items"
            )
            photo = _option_photo(url, (item.get("image") or {}).get("image"))
            if photo:
                key = (observation["normalized"], observation["code"])
                photo_roles.setdefault(photo, set()).add(key)
                if key[0] and not observation["ambiguous"]:
                    color_images.setdefault(key, set()).add(photo)
        variants = []
        seen = {}
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("seller_items"), list):
                raise CrawlError("Technolife seller group is incomplete")
            for offer in group["seller_items"]:
                if not isinstance(offer, dict):
                    raise CrawlError("Technolife seller item is invalid")
                identifier = str(offer.get("_id") or "")
                if not identifier:
                    raise CrawlError("Technolife seller item lacks a stable identifier")
                if identifier in seen:
                    if seen[identifier] != (offer, group.get("color")):
                        raise CrawlError(
                            "Technolife duplicate seller identifier has conflicting claims"
                        )
                    continue
                seen[identifier] = (offer, group.get("color"))
                price = (
                    offer.get("discounted_price")
                    if offer.get("discounted_price") is not None
                    else offer.get("price")
                )
                color = _selected_color(
                    _marketplace_color_observation(
                        group.get("color"), "seller_items_component.color"
                    ),
                    _marketplace_color_observation(offer.get("color"), "seller_items.color"),
                )
                variants.append(
                    {
                        "external_id": identifier,
                        "price": price,
                        "currency": "IRT",
                        "price_kind": "cash",
                        "availability": stock_claim(offer.get("available")),
                        "condition": offer.get("itemCondition"),
                        "color": color["value"],
                        "_color_evidence": color,
                        "warranty": clean(offer.get("guarantee"))[:150],
                        "registration": defaults.get("registration"),
                        "marketplace_seller": offer.get("seller"),
                        "_stock_evidence": {
                            "source": "seller_items.available",
                            "raw": offer.get("available"),
                        },
                        "_price_evidence": {
                            "source": "seller_items",
                            "policy": "regular_toman_price_excludes_loan_bnpl",
                            "raw_price": offer.get("price"),
                            "raw_discounted_price": offer.get("discounted_price"),
                        },
                    }
                )
                selected = schema_claims(
                    offer, "technolife.seller_item", category=defaults["category"]
                )
                if selected:
                    variants[-1]["_selected_identity"] = selected
                if selected_properties := _selected_offer_properties(
                    offer, "technolife.seller_item"
                ):
                    variants[-1]["_selected_properties"] = selected_properties
                _selected_description(
                    variants[-1],
                    defaults["category"],
                    offer.get("description"),
                    "technolife.seller_item.description",
                )
                color_key = (color["value"], color["code"])
                photos = color_images.get(color_key, set())
                if color["status"] == "observed" and len(photos) == 1:
                    photo = next(iter(photos))
                    if photo_roles[photo] == {color_key}:
                        variants[-1]["image_url"] = photo
                        variants[-1]["_image_color_confirmed"] = True
                        variants[-1]["_image_evidence"] = {
                            "source": "product_info.color_items",
                            "color": color["value"],
                            "color_code": color["code"],
                            "image_url": photo,
                        }
        if not variants:
            variants = [
                {
                    "external_id": "unavailable",
                    "price": None,
                    "currency": "IRT",
                    "availability": "out_of_stock",
                    "condition": None,
                }
            ]
        schema = product_schema(soup, str(info["code"]).removeprefix("TLP-"))
        product_facts = schema_claims(
            info, "technolife.product_info", category=defaults["category"]
        )
        product_facts += schema_claims(
            schema, "technolife.product_schema", category=defaults["category"]
        )
        merchant_identifiers = [
            fact
            for fact in product_facts
            if fact["field"] == "part_number"
            and normalize_text(fact.get("value", fact.get("raw"))) in local_codes
        ]
        product_facts = [fact for fact in product_facts if fact not in merchant_identifiers]
        if product_facts and len(variants) == 1:
            for variant in variants:
                variant["_selected_identity"] = [
                    *variant.get("_selected_identity", []),
                    *product_facts,
                ]
        if len(variants) == 1 and variants[0]["external_id"] != "unavailable":
            _selected_description(
                variants[0],
                defaults["category"],
                info.get("description"),
                "technolife.product_info.description",
            )
            _selected_description(
                variants[0],
                defaults["category"],
                schema.get("description"),
                "technolife.product_schema.description",
            )
        offer_conditions(variants, schema, info["title"])
        model = info.get("model") or explicit_title_model(info["title"])
        shared_color_entity = self.shared_color_entity(info, groups, url)
        yield self.record(
            url=urljoin(url, "/product-" + str(info["code"]).removeprefix("TLP-") + "/"),
            external_id=info["code"],
            title=info["title"],
            brand=info["brand"].get("enName") or info["brand"]["name"],
            model=model,
            category=defaults["category"],
            properties=properties,
            image=image,
            variants=variants,
            shared_color_entity=shared_color_entity,
            evidence={
                "model": model,
                "model_raw": info.get("model"),
                "model_source": "retailer.product"
                if info.get("model")
                else "retailer.product_title",
                "merchant_identifiers": merchant_identifiers,
                "shared_color_entity": shared_color_entity,
                "category": info.get("category"),
                "properties": properties,
                "currency_source": "public product state / toman UI",
                "payment_source": "regular seller_items only; cluster_seller_items LOAN/BNPL excluded",
                "image_selection": image_selection,
            },
        )


class FarnaaCrawler(RetailerCrawler):
    host = "farnaa.com"
    parser_version = "farnaa-7"

    def parse_html(self, html, url, defaults=None, mapping=None):
        defaults = defaults or {}
        soup = BeautifulSoup(html, "html.parser")
        product = choose_farnaa_product(soup, url)
        raw_offers = None
        for script in soup.find_all("script"):
            text = script.string or script.get_text()
            for match in re.finditer(r"\bvar\s+variants\s*=\s*(?=\[)", text):
                try:
                    offers, end = json.JSONDecoder().raw_decode(text[match.end() :])
                except ValueError as error:
                    raise CrawlError("Farnaa variant state is invalid") from error
                if not text[match.end() + end :].lstrip().startswith(";"):
                    raise CrawlError("Farnaa variant state is invalid")
                if raw_offers is not None and offers != raw_offers:
                    raise CrawlError("Farnaa variant states conflict")
                raw_offers = offers
        if not isinstance(raw_offers, list):
            raise CrawlError("Farnaa variant state is invalid")
        properties = [
            {
                "label": row["name"],
                "value": row.get("value"),
                "source": f"jsonld.additionalProperty[{index}]",
            }
            for index, row in enumerate(product.get("additionalProperty", []))
            if row.get("name")
        ]
        for index, row in enumerate(soup.select(".specification-item")):
            label, value = (
                row.select_one(".specification-label"),
                row.select_one(".specification-value"),
            )
            if label and value:
                label_text = clean(label.get_text())
                properties.append(
                    {
                        "label": label_text,
                        "value": clean(value.get_text()),
                        "source": f"dom.specification-item[{index}]",
                    }
                )
        model_node = soup.select_one("span.category > p")
        model = clean(model_node.get_text()) if model_node else ""
        # The retailer's color picker and gallery share ProductOptionId. The
        # first tagged full-size slide is the image selected by that color.
        color_images = {}
        image_options = {}
        for item in soup.select("#big-pic > .item[data]"):
            img = item.select_one("img[src]")
            option_id = item.get("data")
            if option_id and img and img.get("src"):
                photo = _option_photo(url, img["src"])
                if photo:
                    color_images.setdefault(option_id, photo)
                    image_options.setdefault(photo, set()).add(option_id)
        colors = [
            _selected_color(
                _marketplace_color_observation(
                    offer.get("ProductOption"), "variants.ProductOption"
                ),
                _marketplace_color_observation(
                    offer.get("Color", offer.get("color")), "variants.color"
                ),
            )
            for offer in raw_offers
        ]
        option_colors = {}
        ambiguous_options = set()
        for offer, color in zip(raw_offers, colors, strict=True):
            option_id = _option_id(offer.get("ProductOptionId"))
            if not option_id:
                continue
            if color["status"] in {"conflict", "ambiguous"}:
                ambiguous_options.add(option_id)
            elif color["value"]:
                option_colors.setdefault(option_id, set()).add(color["value"])
        ambiguous_options.update(key for key, values in option_colors.items() if len(values) > 1)
        variants = [
            {
                "external_id": str(offer["VariantId"]),
                "price": offer.get("SellerPrice"),
                "currency": "IRT",
                "price_kind": "unknown",
                "availability": stock_claim(offer.get("Count")),
                "condition": offer.get("itemCondition"),
                "color": color["value"],
                "_color_evidence": color,
                "warranty": clean(offer.get("Guarantee"))[:150],
                "registration": defaults.get("registration"),
                "_stock_evidence": {"source": "variants.Count", "raw": offer.get("Count")},
                "_price_evidence": {
                    "source": "variants.SellerPrice",
                    "status": "payment_mode_unverified",
                    "raw": offer.get("SellerPrice"),
                },
            }
            for offer, color in zip(raw_offers, colors, strict=True)
        ]
        for variant, offer in zip(variants, raw_offers):
            selected = schema_claims(offer, "farnaa.variant", category=defaults["category"])
            if selected:
                variant["_selected_identity"] = selected
            if selected_properties := _selected_offer_properties(offer, "farnaa.variant"):
                variant["_selected_properties"] = selected_properties
            _selected_description(
                variant,
                defaults["category"],
                offer.get("description") or offer.get("Description"),
                "farnaa.variant.description",
            )
            option_id = _option_id(offer.get("ProductOptionId"))
            if option_id in ambiguous_options:
                variant["color"] = ""
                variant["_color_evidence"].update(
                    status="conflict",
                    value="",
                    code="",
                    conflicting_option_id=option_id,
                    conflicting_option_colors=sorted(option_colors.get(option_id, ())),
                )
            photo = color_images.get(option_id)
            related_colors = [
                option_colors.get(related, set())
                for related in image_options.get(photo, ())
                if related not in ambiguous_options
            ]
            if (
                photo
                and variant["color"]
                and len(related_colors) == len(image_options[photo])
                and all(values == {variant["color"]} for values in related_colors)
            ):
                variant["image_url"] = photo
                variant["_image_color_confirmed"] = True
                variant["_image_evidence"] = {
                    "source": "#big-pic > .item[data]",
                    "product_option_id": option_id,
                    "color": variant["color"],
                    "image_url": photo,
                }
        if not variants:
            variants = [
                {
                    "external_id": "unavailable",
                    "price": None,
                    "currency": "IRT",
                    "availability": "out_of_stock",
                    "condition": None,
                }
            ]
        product_facts = schema_claims(
            product, "farnaa.product_schema", category=defaults["category"]
        )
        if product_facts and len(variants) == 1:
            for variant in variants:
                variant["_selected_identity"] = [
                    *variant.get("_selected_identity", []),
                    *product_facts,
                ]
        if len(variants) == 1 and variants[0]["external_id"] != "unavailable":
            _selected_description(
                variants[0],
                defaults["category"],
                product.get("description"),
                "farnaa.product_schema.description",
            )
        offer_conditions(variants, product, product["name"])
        identifier = re.search(r"/product/(\d+)/", url)
        if identifier is None:
            raise CrawlError("Farnaa product URL lacks an identifier")
        yield self.record(
            url=url,
            external_id=identifier[1],
            title=product["name"],
            brand=product.get("brand", {}).get("name", ""),
            model=model,
            category=defaults["category"],
            properties=properties,
            image=product.get("image", ""),
            variants=variants,
            evidence={
                "model": model,
                "properties": properties,
                "currency_source": "public variants state / toman UI",
                "payment_source": "SellerPrice does not establish paymentType or finalPrice; price kind unknown",
            },
        )
