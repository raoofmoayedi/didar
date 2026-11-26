"""Versioned technical-identity contracts; unknown values are never wildcards."""

import hashlib
import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation, localcontext

NORMALIZATION_VERSION = 2
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩يك", "01234567890123456789یک")
LABELS = {
    "storage_gb": "حافظه (گیگابایت)",
    "ram_gb": "رم (گیگابایت)",
    "network": "شبکه",
    "screen_inches": "اندازه نمایشگر",
    "panel": "نوع پنل",
    "cpu": "پردازنده",
    "gpu": "گرافیک",
    "connectivity": "اتصال",
    "resolution": "وضوح تصویر",
    "refresh_hz": "نرخ تازه‌سازی",
    "connection": "نوع اتصال",
    "anc": "حذف نویز",
    "case_mm": "اندازه قاب",
    "case_material": "جنس قاب",
    "edition": "نسخه",
    "lens": "لنز همراه",
    "network_standard": "استاندارد شبکه",
    "pack_count": "تعداد دستگاه",
    "revision": "نسخه سخت‌افزار",
    "package": "بسته محصول",
    "region": "نسخه منطقه‌ای",
    "authenticity": "اصالت اعلام‌شده",
    "garment_type": "نوع لباس",
    "size": "سایز",
    "material": "جنس پارچه",
    "fit": "قواره",
    "gender": "مناسب برای",
    "style": "سبک",
    "pattern": "طرح",
    "colorway": "طرح رنگ نسخه",
}

# Explicit copy claims only. Absence of a claim never certifies authenticity.
# Avoid word-boundary syntax so the same expression works in SQLite/PostgreSQL.
REPLICA_PATTERN = (
    r"(^|[\s،,;:()\[\]/_\-–])"
    r"(های[\s\u200c-]*کپی|هاي[\s\u200c-]*کپي|هایکپی|کپی|کپي|"
    r"غیر[\s\u200c-]*اصل(?:ی)?|غير[\s\u200c-]*اصل(?:ي)?|فیک|فيک|"
    r"high[\s_-]*copy|copy|replica|counterfeit|fake|non[\s_-]*original)"
    r"($|[\s،,;:()\[\]/_\-–])"
)


def authenticity_attributes(attrs, *texts):
    result = dict(attrs)
    if any(re.search(REPLICA_PATTERN, normalize_text(text)) for text in texts):
        result["authenticity"] = "replica"
    return result


def _profile(name, icon, required, identity):
    return {
        "name": name,
        "icon": icon,
        "version": 1,
        "required": tuple(required) + ("package",),
        "identity": tuple(dict.fromkeys(tuple(identity) + ("package", "region", "authenticity"))),
        "labels": LABELS,
    }


PROFILES = {
    "phone": _profile("موبایل", "phone", ["storage_gb"], ["storage_gb", "ram_gb", "network"]),
    "television": _profile(
        "تلویزیون", "tv", ["screen_inches"], ["screen_inches", "panel", "revision"]
    ),
    "laptop": _profile(
        "لپ‌تاپ",
        "laptop",
        ["cpu", "gpu", "ram_gb", "storage_gb"],
        ["cpu", "gpu", "ram_gb", "storage_gb", "screen_inches", "resolution"],
    ),
    "tablet": _profile(
        "تبلت",
        "tablet",
        ["storage_gb", "connectivity"],
        ["storage_gb", "ram_gb", "connectivity", "screen_inches"],
    ),
    "monitor": _profile(
        "مانیتور",
        "monitor",
        ["screen_inches", "resolution", "refresh_hz"],
        ["screen_inches", "resolution", "refresh_hz", "panel"],
    ),
    "audio": _profile(
        "هدفون و ایرباد", "headphones", ["connection"], ["connection", "anc", "revision"]
    ),
    "watch": _profile(
        "ساعت هوشمند",
        "watch",
        ["case_mm", "connectivity"],
        ["case_mm", "connectivity", "case_material"],
    ),
    "console": _profile(
        "کنسول بازی", "gamepad", ["storage_gb", "edition"], ["storage_gb", "edition", "revision"]
    ),
    "camera": _profile("دوربین دیجیتال", "camera", [], ["lens", "revision"]),
    "network": _profile(
        "مودم و روتر",
        "router",
        ["network_standard", "pack_count"],
        ["network_standard", "pack_count", "revision"],
    ),
    "clothing": _profile(
        "پوشاک",
        "clothing",
        ["garment_type", "size"],
        ["garment_type", "size", "material", "fit", "gender", "style", "pattern", "colorway"],
    ),
}
CLOTHING_ATTRIBUTES = ("garment_type", "size", "material", "fit", "gender", "style", "pattern")
NUMERIC = {"storage_gb", "ram_gb", "screen_inches", "refresh_hz", "case_mm", "pack_count"}
ALIASES = {
    "capacity": "storage_gb",
    "storage": "storage_gb",
    "ram": "ram_gb",
    "screen_size": "screen_inches",
    "refresh_rate": "refresh_hz",
    "bundle": "package",
    "size_mm": "case_mm",
}
BRAND_ALIASES = {
    "اپل": "apple",
    "سامسونگ": "samsung",
    "شیائومی": "xiaomi",
    "سونی": "sony",
    "ایسوس": "asus",
    "لنوو": "lenovo",
    "کانن": "canon",
    "ال جی": "lg",
}
UNKNOWN = {"", "unknown", "نامشخص", "نامعلوم", "null", "none", "n/a", "?"}


def normalize_text(value):
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value)).translate(DIGITS).lower()
    text = text.replace("\u200c", " ").replace("\u200f", "").replace("\u200e", "")
    return re.sub(r"\s+", " ", text).strip()


def normalize_brand(value):
    value = normalize_text(value)
    return BRAND_ALIASES.get(value, value)


def _numeric_attribute(key, text):
    """Parse only units belonging to this dimension, without lossy float arithmetic."""
    text = text.replace("٫", ".").replace("٬", ",")
    match = re.fullmatch(r"((?:\d{1,3}(?:[,\s]\d{3})+|\d+)(?:\.\d+)?)\s*([^\d]*)", text)
    if not match:
        raise ValueError(f"Invalid numeric attribute: {key}")
    unit = re.sub(r"\s+", "", match[2])
    units = {
        "storage_gb": {
            "": 1,
            "gb": 1,
            "gib": 1,
            "گیگ": 1,
            "گیگابایت": 1,
            "tb": 1024,
            "tib": 1024,
            "ترابایت": 1024,
            "mb": Decimal(1) / 1024,
            "mib": Decimal(1) / 1024,
        },
        "ram_gb": {
            "": 1,
            "gb": 1,
            "gib": 1,
            "گیگ": 1,
            "گیگابایت": 1,
            "tb": 1024,
            "tib": 1024,
            "ترابایت": 1024,
            "mb": Decimal(1) / 1024,
            "mib": Decimal(1) / 1024,
        },
        "screen_inches": {"": 1, "inch": 1, "inches": 1, "in": 1, '"': 1, "اینچ": 1},
        "refresh_hz": {"": 1, "hz": 1, "هرتز": 1, "khz": 1000, "کیلوهرتز": 1000},
        "case_mm": {"": 1, "mm": 1, "میلیمتر": 1, "cm": 10, "سانتیمتر": 10},
        "pack_count": {"": 1, "pcs": 1, "count": 1, "عدد": 1, "تایی": 1},
    }
    if unit not in units[key]:
        raise ValueError(f"Incompatible unit for {key}: {unit}")
    try:
        with localcontext() as context:
            context.prec = max(50, len(match[1]) * 2)
            number = Decimal(re.sub(r"[,\s]", "", match[1])) * units[key][unit]
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric attribute: {key}") from exc
    if number <= 0 or not number.is_finite():
        raise ValueError(f"Invalid numeric attribute: {key}")
    if number == number.to_integral_value():
        return int(number)
    if key == "pack_count":
        raise ValueError("pack_count must be a whole number")
    converted = float(number)
    if Decimal(str(converted)) != number:
        raise ValueError(f"Numeric precision cannot be represented safely: {key}")
    return converted


def normalize_attributes(category_slug, attrs):
    if category_slug not in PROFILES:
        raise ValueError("Unknown category")
    if not isinstance(attrs, dict):
        raise ValueError("Attributes must be an object")
    result = {}
    for raw_key, value in attrs.items():
        raw_key = normalize_text(raw_key)
        key = ALIASES.get(raw_key, raw_key)
        text = normalize_text(value)
        if value is None or text in UNKNOWN:
            continue
        if key in NUMERIC:
            normalized = _numeric_attribute(key, text)
        elif isinstance(value, bool):
            normalized = value
        elif isinstance(value, (dict, list)):
            if key in PROFILES[category_slug]["identity"]:
                raise ValueError(f"Identity attribute must be scalar: {key}")
            normalized = value
        else:
            normalized = text
            if (
                category_slug == "clothing"
                and key == "garment_type"
                and text
                in {
                    "تی شرت",
                    "تی‌شرت",
                    "تیشرت",
                    "t-shirt",
                    "tshirt",
                    "t shirt",
                }
            ):
                normalized = "تیشرت"
            if key == "connectivity" and text in {"wi-fi", "wi fi", "wifi only", "وای فای"}:
                normalized = "wifi"
            if key == "anc":
                if text in {"true", "yes", "1", "بله", "دارد"}:
                    normalized = True
                elif text in {"false", "no", "0", "خیر", "ندارد"}:
                    normalized = False
        if key in result and result[key] != normalized:
            raise ValueError(f"Conflicting aliases for identity attribute: {key}")
        result[key] = normalized
    return result


def missing_identity(category_slug, brand, model, attrs):
    attrs = normalize_attributes(category_slug, attrs)
    missing = [key for key in PROFILES[category_slug]["required"] if key not in attrs]
    # Explicitly contradictory source evidence cannot qualify for matching,
    # even when the disputed field is optional in the category contract.
    if attrs.get("identity_conflicts"):
        missing.append("source_identity_conflict")
    for key, value in (("brand", brand), ("model", model)):
        if normalize_text(value) in UNKNOWN:
            missing.append(key)
    # Kit composition needs a lens identifier, never infer it from the photograph.
    if category_slug == "camera" and attrs.get("package") == "kit" and not attrs.get("lens"):
        missing.append("lens")
    return missing


def identity_conflicts(category_slug, left_attrs, right_attrs):
    left = normalize_attributes(category_slug, left_attrs)
    right = normalize_attributes(category_slug, right_attrs)
    conflicts = [
        key
        for key in PROFILES[category_slug]["identity"]
        if key in left and key in right and left[key] != right[key]
    ]
    # A known replica cannot use an unspecified authenticity as a matching bridge.
    if (left.get("authenticity") == "replica") != (right.get("authenticity") == "replica"):
        conflicts.append("authenticity")
    return sorted(set(conflicts))


def identity_key(category_slug, brand, model, attrs):
    normalized = normalize_attributes(category_slug, attrs)
    data = [
        category_slug,
        normalize_brand(brand),
        normalize_text(model),
        {key: normalized[key] for key in PROFILES[category_slug]["identity"] if key in normalized},
    ]
    if normalized.get("identity_conflicts"):
        # Quarantine is a separate revision even when a disputed optional field
        # was already absent. Healthy identities keep their existing keys.
        data.append({"source_identity_conflicts": normalized["identity_conflicts"]})
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
