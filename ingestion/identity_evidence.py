"""Facts from the selected public product and offer, with an immutable scope."""

import re

from catalog.colors import normalize_color
from catalog.profiles import (
    ALIASES,
    EXACT_FIELDS,
    LABELS,
    NUMERIC,
    PROFILES,
    UNKNOWN,
    authenticity_attributes,
    normalize_attributes,
    normalize_text,
)
from ingestion.digital_evidence import (
    digital_property_claims,
    digital_text_claims,
    digital_typed_fields,
    reconcile_digital_claims,
)

# Recognize only labelled properties. A local SKU, product URL or photograph is
# never a manufacturer identifier or proof of a particular configuration.
PUBLIC_IDENTITY_SCOPE = "public-selected-v2"
SELECTED_CLAIM_POLICY = "typed-v4"
_TYPED_CLAIM_POLICIES = {"typed-v3", SELECTED_CLAIM_POLICY}

_PACKAGE_ALIASES = {
    "استاندارد": "standard",
    "بسته استاندارد": "standard",
    "بسته بندی استاندارد": "standard",
    "standard package": "standard",
    "standard retail package": "standard",
    "فقط بدنه": "body",
    "body only": "body",
    "کیت": "kit",
    "باندل": "bundle",
}


PROPERTY_LABELS = {
    "storage_gb": (
        "حافظه داخلی",
        "ظرفیت حافظه داخلی",
        "ظرفیت حافظه",
        "internal storage",
        "storage capacity",
    ),
    "ram_gb": (
        "رم",
        "حافظه رم",
        "حافظه ram",
        "ظرفیت رم",
        "ظرفیت حافظه رم",
        "ظرفیت حافظه ram",
        "ram capacity",
    ),
    "network": ("شبکه ارتباطی", "شبکه های ارتباطی", "شبکه اینترنت", "mobile network"),
    "screen_inches": (
        "اندازه صفحه نمایش",
        "سایز صفحه نمایش",
        "اندازه نمایشگر",
        "سایز نمایشگر",
        "اندازه صفحه",
        "screen size",
        "display diagonal",
    ),
    "panel": (
        "نوع پنل",
        "پنل",
        "تکنولوژی پنل",
        "تکنولوژی صفحه نمایش",
        "نوع صفحه نمایش",
        "panel type",
        "display technology",
    ),
    "resolution": (
        "رزولوشن",
        "رزولوشن صفحه نمایش",
        "وضوح تصویر",
        "display resolution",
        "screen resolution",
    ),
    "refresh_hz": (
        "نرخ تازه سازی",
        "نرخ نوسازی",
        "نرخ نوسازی تصویر",
        "نرخ بروزرسانی",
        "نرخ به روز رسانی",
        "refresh rate",
    ),
    "cpu": (
        "مدل پردازنده",
        "مدل پردازنده مرکزی",
        "نوع پردازنده - cpu",
        "پردازنده مرکزی",
        "processor model",
    ),
    "gpu": (
        "پردازنده گرافیکی",
        "مدل پردازنده گرافیکی",
        "مدل کارت گرافیک",
        "پردازنده گرافیکی - gpu",
        "graphics processor",
        "graphics card model",
    ),
    "connection": ("نوع اتصال", "connection type"),
    "connectivity": ("نوع اتصال", "نوع ارتباط", "connectivity type"),
    "case_mm": ("اندازه قاب", "قطر قاب", "سایز قاب", "سایز ساعت", "case size", "case diameter"),
    "edition": ("نسخه کنسول", "نسخه محصول", "console edition"),
    "lens": ("لنز همراه", "kit lens", "included lens"),
    "revision": ("نسخه سخت افزار", "بازبینی سخت افزار", "hardware revision"),
    "network_standard": (
        "استاندارد بی سیم",
        "استاندارد شبکه بی سیم",
        "استانداردهای بی سیم",
        "wireless standard",
    ),
    "package": ("نوع بسته بندی", "بسته بندی", "نوع بسته", "package type", "packaging type"),
    "garment_type": ("نوع لباس",),
    "material": ("جنس", "جنس پارچه"),
    "fit": ("قواره", "تنخور"),
    "gender": ("جنسیت", "مناسب برای"),
    "pattern": ("طرح",),
    "style": ("استایل", "سبک"),
    "part_number": ("part number", "manufacturer part number", "mpn", "پارت نامبر", "شماره قطعه"),
    "gtin": ("gtin8", "gtin12", "gtin13", "gtin14", "ean", "upc"),
    "registration": ("وضعیت رجیستری", "registration status", "رجیستری"),
    "activation": ("وضعیت فعال سازی", "activation status", "وضعیت اکتیو"),
    "sim_configuration": ("نوع سیم کارت", "تعداد سیم کارت", "sim configuration"),
    "region": ("ریجن", "نسخه منطقه ای", "region"),
    "pack_count": ("تعداد در بسته", "تعداد دستگاه در بسته", "pack count", "pack size"),
    "disk_type": ("نوع حافظه داخلی", "نوع دیسک", "storage type", "disk type"),
    "ssd_gb": ("ظرفیت ssd", "ظرفیت حافظه ssd", "ssd capacity"),
    "hdd_gb": ("ظرفیت hdd", "ظرفیت هارد دیسک", "hdd capacity"),
    "vram_gb": ("حافظه اختصاصی گرافیک", "حافظه کارت گرافیک", "vram", "video memory"),
    "article_number": ("article number", "کد مدل سازنده", "شماره طرح سازنده"),
    "style_code": ("style code", "کد طرح سازنده"),
    "size": ("سایز", "اندازه"),
    "size_system": ("سیستم سایزبندی", "نظام سایزبندی", "size system"),
    "size_range": ("size range", "محدوده سایز"),
    "age_group": ("age group", "گروه سنی"),
    "age_range": ("age range", "محدوده سنی"),
    "measurements": ("measurements", "اندازه های لباس"),
    "colorway": ("colorway", "طرح رنگ نسخه", "color", "رنگ"),
    "package_signature": ("package contents", "محتویات بسته", "اقلام همراه"),
    "copy_playable": ("copy playable", "کپی خور"),
    "modification": ("modification", "نوع تغییر سخت افزاری"),
}

SCHEMA_FIELDS = {
    "mpn": "part_number",
    "partNumber": "part_number",
    "gtin8": "gtin",
    "gtin12": "gtin",
    "gtin13": "gtin",
    "gtin14": "gtin",
    "gtin": "gtin",
    "registration": "registration",
    "registrationStatus": "registration",
    "activation": "activation",
    "activationStatus": "activation",
    "simConfiguration": "sim_configuration",
    "region": "region",
    "packCount": "pack_count",
    "numberOfItems": "pack_count",
    "sizeSystem": "size_system",
    "sizeRange": "size_range",
    "ageGroup": "age_group",
    "ageRange": "age_range",
    "articleNumber": "article_number",
    "styleCode": "style_code",
    "colorway": "colorway",
    "measurements": "measurements",
    "packageSignature": "package_signature",
    "copyPlayable": "copy_playable",
    "modification": "modification",
}


def selected_claim(field, raw, source):
    return {"field": field, "raw": raw, "source": source}


def _scalar(value):
    return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _known(value):
    return _scalar(value) and normalize_text(value) not in UNKNOWN | {"-", "—", "–"}


def _property_field(label, category):
    applicable = set(EXACT_FIELDS.get(category, ())) if category else set(PROPERTY_LABELS)
    canonical = ALIASES.get(label, label)
    if canonical in applicable:
        return canonical
    matches = [
        field
        for field in applicable
        if label
        in {
            normalize_text(alias)
            for alias in (*PROPERTY_LABELS.get(field, ()), LABELS.get(field, ""))
        }
    ]
    return matches[0] if len(matches) == 1 else None


def property_claims(properties, source, *, category=""):
    if isinstance(properties, dict):
        properties = [{"label": key, "value": value} for key, value in properties.items()]
    claims = digital_property_claims(category, properties, source)
    typed = digital_typed_fields(category)
    for row in properties or []:
        if not isinstance(row, dict):
            continue
        label = normalize_text(row.get("label")).rstrip(":：").strip()
        unit_match = re.fullmatch(r"(.+?)\s*\(([^()]+)\)", label)
        field = _property_field(label, category)
        if field is None and unit_match:
            field = _property_field(unit_match[1], category)
        if field in typed:
            continue
        value = row.get("value")
        if field and (
            _known(value) or (field in {"anc", "copy_playable"} and isinstance(value, bool))
        ):
            # A labelled but unitless disk capacity is not a GB observation.
            if (
                field in NUMERIC - {"pack_count", "sim_count"}
                and label != field
                and re.fullmatch(r"\d+(?:[.٫]\d+)?", normalize_text(value))
            ):
                if not unit_match:
                    continue
                claim = selected_claim(field, value, row.get("source") or f"{source}.{label}")
                claim["value"] = f"{value} {unit_match[2]}"
            else:
                claim = selected_claim(field, value, row.get("source") or f"{source}.{label}")
            if field == "package" and normalize_text(value) in _PACKAGE_ALIASES:
                claim["value"] = _PACKAGE_ALIASES[normalize_text(value)]
            claims.append(claim)
    return claims


def labelled_text_rows(text, source):
    """Keep explicit label/value lines in a selected product description.

    Delimiters are preserved by the raw text stored with the observation. A
    colon within a URL, a prose sentence or a value never supplies a field.
    """
    if not isinstance(text, str) or len(text) > 12000:
        return []
    rows = []
    for line in re.split(r"[\r\n;؛]+", text):
        match = re.fullmatch(r"\s*([^:：]{1,100}?)\s*[:：]\s*(.{1,500})\s*", line)
        if match:
            rows.append({"label": match[1].strip(), "value": match[2].strip(), "source": source})
    return rows


def description_claims(category, text, source):
    """Only explicit labelled specifications are automatic description facts."""
    return property_claims(labelled_text_rows(text, source), source, category=category)


def schema_claims(node, source, *, category="", properties=None):
    """Selected node only. Never inherit identifiers from a ProductGroup."""
    claims = property_claims(properties, source, category=category)
    fields = {**{field: field for field in EXACT_FIELDS.get(category, ())}, **SCHEMA_FIELDS}
    typed = digital_typed_fields(category)
    for key, field in fields.items():
        raw = node.get(key)
        if field == "package" and raw is not None:
            claims.extend(
                property_claims(
                    [{"label": "package", "value": raw, "source": f"{source}.{key}"}],
                    source,
                    category=category,
                )
            )
            continue
        if field in typed:
            if raw is not None:
                claims.extend(
                    digital_property_claims(
                        category,
                        [{"label": field, "value": raw, "source": f"{source}.{key}"}],
                        source,
                    )
                )
            continue
        if _known(raw) or (field in {"anc", "copy_playable"} and isinstance(raw, bool)):
            claims.append(selected_claim(field, raw, f"{source}.{key}"))
        elif field == "measurements" and isinstance(raw, dict) and raw:
            claims.append(selected_claim(field, raw, f"{source}.{key}"))
    if category == "clothing":
        color = node.get("color")
        if _known(color):
            claims.append(selected_claim("colorway", color, f"{source}.color"))
        size = node.get("size")
        if isinstance(size, dict):
            for key, field in (("name", "size"), ("sizeSystem", "size_system")):
                if _known(size.get(key)):
                    claims.append(selected_claim(field, size[key], f"{source}.size.{key}"))
        elif _known(size):
            claims.append(selected_claim("size", size, f"{source}.size"))
    return reconcile_digital_claims(claims)


def title_claims(category, title, source):
    """Only explicit, scoped title claims; never scan a complete HTML page."""
    text = normalize_text(title)
    if not text:
        return []
    claims = digital_text_claims(category, title, source)

    def add(field, value, raw):
        claims.append({"field": field, "source": source, "raw": raw, "value": value})

    from ingestion.retailer_claims import explicit_package

    package, _ = explicit_package({}, title, "")
    if package:
        add("package", package, title)
    if category in {"phone", "tablet", "console", "laptop"}:
        for match in re.finditer(
            r"(?<!\w)(?:part\s+number|پارت\s*نامبر)(?:\s*[:：]\s*|\s+)([a-z0-9][a-z0-9./_-]{1,35})(?![a-z0-9./_-])",
            text,
        ):
            if re.search(r"[a-z]", match[1]):
                add("part_number", match[1], match[0])
    for pattern in (r"\bpack\s+of\s+(\d+)\b", r"(?<!\w)بسته\s+(\d+)\s+عددی(?!\w)"):
        for match in re.finditer(pattern, text):
            add("pack_count", match[1], match[0])
    if category == "console" and not re.search(r"بدون\s+کپی\s*خور|غیر\s*کپی\s*خور", text):
        for match in re.finditer(r"(?<!\w)کپی\s*خور(?!\w)", text):
            add("copy_playable", True, match[0])
    if category == "watch":
        sizes = list(re.finditer(r"(?<![\d.])(\d{2}(?:\.\d+)?)\s*(?:mm|میلی\s*متری?)(?!\w)", text))
        # A title with multiple dimensions or an explicit strap dimension does
        # not identify the case size.
        if len(sizes) == 1 and not re.search(r"(?:بند|strap|band)\s+(?:سایز\s+|size\s+)?\d", text):
            match = sizes[0]
            if 20 <= float(match[1]) <= 65 and re.search(r"(?:ساعت|watch|واچ)", text):
                add("case_mm", match[1] + " mm", match[0])
    return claims


def source_identity_attributes(category, record, item, *, enrich=False):
    """Reconstruct one revision deterministically from its own raw snapshot item."""
    from catalog.comparison_identity import normalize_package_signature
    from catalog.profiles import EXACT_CONTRACT, EXACT_FIELDS, normalize_gtin

    common, specific = record.get("attributes") or {}, item.get("attributes") or {}
    model = item.get("model", record.get("model", ""))
    attrs = authenticity_attributes(
        {**common, **specific}, record.get("title", ""), item.get("title", ""), model
    )
    if not enrich:
        return normalize_attributes(category, attrs), {}

    explicit_contract = attrs.get("identity_contract") == EXACT_CONTRACT
    applicable = set(EXACT_FIELDS[category])
    # A new strict field inherited from defaults or another ProductGroup member
    # does not certify this selected SKU. Require selected facts for those fields.
    strict_only = applicable - set(PROFILES[category]["identity"])
    unverified = {}
    if not explicit_contract:
        for key in strict_only:
            if key in attrs:
                unverified[key] = attrs.pop(key)
    evidence = {}
    selected = item.get("_selected_identity") or []
    policy = item.get("_selected_claim_policy")
    canonical_package = item.get("_deterministic_fact_policy") == "selected-facts-v1"
    if policy in _TYPED_CLAIM_POLICIES:
        selected = reconcile_digital_claims(selected)
    for claim in selected:
        if not isinstance(claim, dict) or claim.get("field") not in applicable:
            continue
        field = claim["field"]
        raw = claim.get("value", claim.get("raw"))
        if policy == SELECTED_CLAIM_POLICY and field == "colorway":
            raw = normalize_color(raw)
        observation = {"source": claim.get("source"), "raw": claim.get("raw")}
        try:
            normalized = normalize_attributes(
                category, {field: raw, "identity_contract": EXACT_CONTRACT}
            )
            value = normalized.get(field)
            if field == "package_signature" and canonical_package:
                value = normalize_package_signature(value) or value
            allowed = {
                "registration": {"registered", "unregistered"},
                "activation": {"active", "not_active", "not_applicable"},
                "sim_configuration": {
                    "single_sim",
                    "dual_sim",
                    "single_physical",
                    "dual_physical",
                    "physical_esim",
                    "dual_esim",
                    "esim_only",
                },
                "disk_type": {"ssd", "hdd", "ssd+hdd", "sshd"},
            }.get(field)
            if field == "gtin":
                value = normalize_gtin(raw) or None
            elif allowed is not None and value not in allowed:
                value = None
            elif field == "copy_playable" and not isinstance(value, bool):
                value = None
            if value is not None:
                observation["normalized"] = value
        except (TypeError, ValueError):
            value = None
        if value is not None:
            evidence.setdefault(field, {"observations": []})["observations"].append(observation)

    conflicts = set(attrs.get("identity_conflicts", []))
    color_scope_applied = False
    if policy == SELECTED_CLAIM_POLICY and category == "clothing":
        selected_color = item.get("_color_evidence")
        if isinstance(selected_color, dict) and selected_color.get("status") == "conflict":
            color_scope_applied = True
            conflicts.add("colorway")
            attrs.pop("colorway", None)
            evidence.setdefault("colorway", {"observations": []})
        elif (
            isinstance(selected_color, dict)
            and selected_color.get("status") == "missing"
            and "colorway" not in evidence
        ):
            color_scope_applied = True
            attrs.pop("colorway", None)
        offered = normalize_color(item.get("color"))
        if offered and "colorway" in evidence:
            observations = evidence["colorway"]["observations"]
            if any(row["normalized"] != offered for row in observations):
                observations.append(
                    {"source": "variant.color", "raw": item.get("color"), "normalized": offered}
                )
    meaningful = explicit_contract or color_scope_applied
    for field, entry in evidence.items():
        values = []
        for observation in entry["observations"]:
            value = observation["normalized"]
            if value not in values:
                values.append(value)
        if field in attrs:
            old = normalize_attributes(
                category, {field: attrs[field], "identity_contract": EXACT_CONTRACT}
            ).get(field)
            if policy in _TYPED_CLAIM_POLICIES and field == "package":
                old = _PACKAGE_ALIASES.get(old, old)
            if field == "package_signature" and canonical_package:
                old = normalize_package_signature(old) or old
            if policy == SELECTED_CLAIM_POLICY and field == "colorway":
                old = normalize_color(old) or None
            if policy in _TYPED_CLAIM_POLICIES and field in digital_typed_fields(category):
                typed_old = [
                    claim.get("value", claim.get("raw"))
                    for claim in digital_property_claims(
                        category, {field: attrs[field]}, "record.attributes"
                    )
                    if claim["field"] == field
                ]
                if typed_old and all(value == typed_old[0] for value in typed_old):
                    old = normalize_attributes(
                        category, {field: typed_old[0], "identity_contract": EXACT_CONTRACT}
                    ).get(field)
                # A broad observation and a more precise compatible one (for
                # example wireless + Bluetooth) describe the same selected SKU.
                prior = {"field": field, "value": old, "source": "record.attributes"}
                combined = reconcile_digital_claims(
                    [{"field": field, "value": value} for value in values] + [prior]
                )
                if prior not in combined:
                    old = None
            if old is not None and old not in values:
                values.append(old)
                entry["observations"].append(
                    {"source": "record.attributes", "raw": attrs[field], "normalized": old}
                )
        if len(values) > 1 or field in conflicts:
            attrs.pop(field, None)
            conflicts.add(field)
            entry["status"] = "conflict"
            meaningful = True
        elif values:
            attrs[field] = values[0]
            entry.update(status="observed", value=values[0])
            meaningful = True
    if conflicts:
        attrs["identity_conflicts"] = sorted(conflicts)
    # Retain configured/inherited descriptive metadata for inspection without
    # adding it to the strict identity key or crediting it as selected evidence.
    unverified = {key: value for key, value in unverified.items() if key not in attrs}
    if unverified:
        attrs["unverified_identity_attributes"] = unverified
    if meaningful:
        attrs["identity_contract"] = EXACT_CONTRACT
    return normalize_attributes(category, attrs), evidence


def snapshot_identity_evidence(raw, external_id):
    """Only compare observations belonging to this specific source variant."""
    if not isinstance(raw, dict):
        return None
    items = raw.get("variants", [raw])
    if not isinstance(items, list):
        return None
    matches = [
        item
        for item in items
        if isinstance(item, dict) and str(item.get("external_id", "default")).strip() == external_id
    ]
    if len(matches) != 1:
        return None
    item = matches[0]
    evidence = {
        key: item[key]
        for key in (
            "_identity_contract",
            "_identity_evidence",
            "_selected_claim_policy",
            "_deterministic_fact_policy",
            "_selected_identity",
            "_selected_entity",
            "_selected_properties",
            "_selected_text",
            "_registration_evidence",
            "_color_evidence",
            "_image_evidence",
            "_image_color_verification",
        )
        if item.get(key)
    }
    if (
        item.get("_image_color_confirmed")
        or item.get("_image_evidence")
        or item.get("_image_color_verification")
    ):
        evidence["color_image"] = {
            "url": item.get("image_url"),
            "color": item.get("color"),
            "confirmed": item.get("_image_color_confirmed") is True,
        }
    return evidence or None
