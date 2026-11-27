"""Facts from the selected public product and offer, with an immutable scope."""

import re

from catalog.profiles import (
    EXACT_FIELDS,
    NUMERIC,
    PROFILES,
    UNKNOWN,
    authenticity_attributes,
    normalize_attributes,
    normalize_text,
)

# Recognize only labelled properties. A local SKU, product URL or photograph is
# never a manufacturer identifier or proof of a particular configuration.
PUBLIC_IDENTITY_SCOPE = "public-selected-v2"


PROPERTY_LABELS = {
    "storage_gb": ("حافظه داخلی", "ظرفیت حافظه داخلی", "ظرفیت حافظه"),
    "ram_gb": ("حافظه رم", "حافظه ram", "ظرفیت رم"),
    "network": ("شبکه ارتباطی", "شبکه اینترنت"),
    "package": ("نوع بسته بندی", "بسته بندی", "نوع بسته"),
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


def property_claims(properties, source, *, category=""):
    if isinstance(properties, dict):
        properties = [{"label": key, "value": value} for key, value in properties.items()]
    claims = []
    for row in properties or []:
        if not isinstance(row, dict):
            continue
        label = normalize_text(row.get("label"))
        field = (
            label
            if label in EXACT_FIELDS.get(category, ())
            else next(
                (key for key, aliases in PROPERTY_LABELS.items() if label in {key, *aliases}), None
            )
        )
        value = row.get("value")
        if field and _known(value):
            # A labelled but unitless disk capacity is not a GB observation.
            if (
                field in NUMERIC - {"pack_count", "sim_count"}
                and label != field
                and re.fullmatch(r"\d+(?:[.٫]\d+)?", normalize_text(value))
            ):
                continue
            claims.append(selected_claim(field, value, row.get("source") or f"{source}.{label}"))
    return claims


def schema_claims(node, source, *, category="", properties=None):
    """Selected node only. Never inherit identifiers from a ProductGroup."""
    claims = property_claims(properties, source, category=category)
    fields = {**{field: field for field in EXACT_FIELDS.get(category, ())}, **SCHEMA_FIELDS}
    for key, field in fields.items():
        raw = node.get(key)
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
    return claims


def title_claims(category, title, source):
    """Only explicit, scoped title claims; never scan a complete HTML page."""
    text = normalize_text(title)
    if not text:
        return []
    claims = []

    def add(field, value, raw):
        claims.append({"field": field, "source": source, "raw": raw, "value": value})

    if category == "phone":
        negative = r"(?<!\w)(?:unregistered|not\s+registered|بدون\s+رجیستری|رجیستر\s*نشده)(?!\w)"
        for match in re.finditer(negative, text):
            add("registration", "unregistered", match[0])
        registered = r"(?<!\w)(?:registered|رجیستر\s*شده)(?!\w)"
        for match in re.finditer(registered, re.sub(negative, " ", text)):
            add("registration", "registered", match[0])
        inactive = r"(?<!\w)(?:not[ -]+activ(?:e|ated)|unactivated|non[ -]+activated|نات\s*اکتیو|اکتیو\s*نشده|فعال\s*نشده|غیر\s*فعال\s*شده)(?!\w)"
        for match in re.finditer(inactive, text):
            add("activation", "not_active", match[0])
        active = r"(?<!\w)(?:activated|اکتیو\s*شده|فعال\s*شده|active\s+(?:registered|رجیستر\s*شده))(?!\w)"
        for match in re.finditer(active, re.sub(inactive, " ", text)):
            add("activation", "active", match[0])
        for value, pattern in (
            ("single_sim", r"(?<!\w)(?:single[ -]+sim|تک\s*سیم\s*کارت|یک\s*سیم\s*کارت)(?!\w)"),
            ("dual_sim", r"(?<!\w)(?:dual[ -]+sim|دو\s*سیم\s*کارت)(?!\w)"),
        ):
            for match in re.finditer(pattern, text):
                add("sim_configuration", value, match[0])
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
    return claims


def source_identity_attributes(category, record, item, *, enrich=False):
    """Reconstruct one revision deterministically from its own raw snapshot item."""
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
    for claim in item.get("_selected_identity") or []:
        if not isinstance(claim, dict) or claim.get("field") not in applicable:
            continue
        field = claim["field"]
        raw = claim.get("value", claim.get("raw"))
        observation = {"source": claim.get("source"), "raw": claim.get("raw")}
        try:
            normalized = normalize_attributes(
                category, {field: raw, "identity_contract": EXACT_CONTRACT}
            )
            value = normalized.get(field)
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
    meaningful = explicit_contract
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
    """Only compare the evidence belonging to this source variant."""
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
    if len(matches) != 1 or not matches[0].get("_identity_contract"):
        return None
    return matches[0].get("_identity_contract"), matches[0].get("_identity_evidence")
