"""Versioned technical-identity contracts; unknown values are never wildcards."""

import hashlib
import json
import re
import unicodedata
from decimal import Decimal, InvalidOperation, localcontext
from functools import lru_cache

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
    "gtin": "شناسهٔ کالای جهانی",
    "part_number": "شماره قطعه سازنده",
    "article_number": "شناسهٔ طرح سازنده",
    "style_code": "کد طرح",
    "registration": "وضعیت رجیستری",
    "activation": "وضعیت فعال‌سازی",
    "sim_configuration": "ترکیب سیم‌کارت",
    "sim_count": "تعداد سیم‌کارت",
    "disk_type": "نوع حافظه ذخیره‌سازی",
    "ssd_gb": "ظرفیت SSD (گیگابایت)",
    "hdd_gb": "ظرفیت HDD (گیگابایت)",
    "vram_gb": "حافظه گرافیکی (گیگابایت)",
    "gpu_memory_type": "نوع حافظه گرافیکی",
    "size_system": "سیستم سایزبندی",
    "size_range": "بازه سایز",
    "measurements": "اندازه‌های لباس",
    "age_group": "گروه سنی",
    "age_range": "بازه سنی",
    "package_signature": "ترکیب دقیق بسته",
    "band_type": "نوع بند",
    "form_factor": "فرم و طراحی",
    "sensor_format": "نوع حسگر",
    "drive_type": "نوع درایو",
    "copy_playable": "قابلیت اجرای بازی کپی",
    "modification": "تغییرات دستگاه",
    "main_camera_mp": "دوربین اصلی (مگاپیکسل)",
    "front_camera_mp": "دوربین سلفی (مگاپیکسل)",
    "battery_mah": "ظرفیت باتری (میلی‌آمپرساعت)",
}

# Explicit copy claims only. Absence of a claim never certifies authenticity.
# Avoid word-boundary syntax so the same expression works in SQLite/PostgreSQL.
REPLICA_PATTERN = (
    r"(^|[\s،,;:()\[\]/_\-–])"
    r"(های[\s\u200c-]*کپی|هاي[\s\u200c-]*کپي|هایکپی|"
    r"کپی(?![\s\u200c-]*خور)|کپي(?![\s\u200c-]*خور)|"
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
# The original profiles define pre-existing identity hashes. Exact matching
# expands their discriminators without rewriting historical identity keys.
EXACT_CONTRACT = "exact-v2"
EXACT_COMMON = ("gtin", "part_number", "pack_count", "package_signature")
_EXACT_EXTRAS = {
    "phone": ("registration", "activation", "sim_configuration", "sim_count", "revision"),
    "television": ("resolution", "refresh_hz"),
    "laptop": ("disk_type", "ssd_gb", "hdd_gb", "vram_gb", "gpu_memory_type", "revision", "panel"),
    "tablet": (
        "network",
        "sim_configuration",
        "sim_count",
        "registration",
        "activation",
        "revision",
    ),
    "monitor": ("revision",),
    "audio": ("form_factor", "edition"),
    "watch": ("band_type", "edition", "revision"),
    "console": ("drive_type", "copy_playable", "modification"),
    "camera": ("sensor_format",),
    "network": ("connectivity",),
    "clothing": (
        "article_number",
        "style_code",
        "size_system",
        "size_range",
        "measurements",
        "age_group",
        "age_range",
    ),
}
EXACT_FIELDS = {
    category: tuple(dict.fromkeys((*profile["identity"], *EXACT_COMMON, *_EXACT_EXTRAS[category])))
    for category, profile in PROFILES.items()
}
_EXACT_REQUIRED_EXTRAS = {
    "phone": ("ram_gb", "network", "sim_configuration", "registration"),
    "television": ("panel", "resolution"),
    "laptop": ("disk_type", "screen_inches", "resolution"),
    "tablet": ("ram_gb", "screen_inches"),
    "monitor": ("panel",),
    "audio": ("anc",),
    "watch": ("case_material",),
    "console": (),
    "camera": (),
    "network": ("revision",),
    "clothing": ("size_system", "colorway", "pack_count"),
}
EXACT_REQUIRED = {
    category: tuple(dict.fromkeys((*profile["required"], *_EXACT_REQUIRED_EXTRAS[category])))
    for category, profile in PROFILES.items()
}
_LEGACY_NUMERIC = {
    "storage_gb",
    "ram_gb",
    "screen_inches",
    "refresh_hz",
    "case_mm",
    "pack_count",
}
_EXACT_NUMERIC = {
    "ssd_gb",
    "hdd_gb",
    "vram_gb",
    "sim_count",
    "main_camera_mp",
    "front_camera_mp",
    "battery_mah",
}
NUMERIC = _LEGACY_NUMERIC | _EXACT_NUMERIC
_STORAGE_FIELDS = {"ssd_gb", "hdd_gb", "vram_gb"}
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
    text = str(value)
    # Identity checks repeatedly normalize the same keys, units, and models.
    # Cache only small immutable strings, not arbitrary catalog dictionaries.
    return _cached_normalize_text(text) if len(text) <= 256 else _normalize_text(text)


def _normalize_text(text):
    text = unicodedata.normalize("NFKC", text).translate(DIGITS).lower()
    text = text.replace("\u200c", " ").replace("\u200f", "").replace("\u200e", "")
    return re.sub(r"\s+", " ", text).strip()


@lru_cache(maxsize=8192)
def _cached_normalize_text(text):
    return _normalize_text(text)


def normalize_brand(value):
    value = normalize_text(value)
    return BRAND_ALIASES.get(value, value)


def normalize_gtin(value):
    """Return a check-digit-validated GTIN in its fourteen-digit representation."""
    text = normalize_text(value)
    digits = re.sub(r"[\s-]+", "", text)
    if not re.fullmatch(r"\d{8}|\d{12}|\d{13}|\d{14}", digits, re.ASCII) or not digits.strip("0"):
        return ""
    total = sum(
        int(digit) * (3 if offset % 2 else 1) for offset, digit in enumerate(reversed(digits))
    )
    if total % 10:
        return ""
    return digits.zfill(14)


_EXACT_VALUE_ALIASES = {
    "registration": {
        "رجیستر شده": "registered",
        "رجیسترشده": "registered",
        "رجیستر نشده": "unregistered",
        "رجیسترنشده": "unregistered",
    },
    "activation": {
        "not active": "not_active",
        "not-active": "not_active",
        "non active": "not_active",
        "non-active": "not_active",
        "inactive": "not_active",
        "نات اکتیو": "not_active",
        "اکتیو": "active",
        "not applicable": "not_applicable",
    },
    "sim_configuration": {
        "single sim": "single_sim",
        "dual sim": "dual_sim",
        "تک سیم کارت": "single_sim",
        "دو سیم کارت": "dual_sim",
        "single physical": "single_physical",
        "dual physical": "dual_physical",
        "dual physical sim": "dual_physical",
        "physical + esim": "physical_esim",
        "physical+esim": "physical_esim",
        "dual esim": "dual_esim",
        "esim only": "esim_only",
    },
    "size_system": {
        "european": "eu",
        "europe": "eu",
        "اروپایی": "eu",
        "letter": "alpha",
        "alphabetic": "alpha",
        "free size": "free_size",
        "فری سایز": "free_size",
    },
    "disk_type": {
        "ssd + hdd": "ssd+hdd",
        "hdd + ssd": "ssd+hdd",
        "hdd+ssd": "ssd+hdd",
    },
}


def _normalize_measurements(value):
    if not isinstance(value, dict):
        if not isinstance(value, str):
            raise ValueError("Measurements must be named values or explicit text")
        return normalize_text(value)
    result = {}
    for raw_name, raw_value in value.items():
        if isinstance(raw_value, (dict, list, bool)) or raw_value is None:
            raise ValueError("Measurement values must be explicit scalars")
        name = normalize_text(raw_name)
        measured = normalize_text(raw_value)
        if name in UNKNOWN or measured in UNKNOWN:
            continue
        if name in result and result[name] != measured:
            raise ValueError("Conflicting measurement labels")
        result[name] = measured
    return result


def _numeric_attribute(key, text):
    return (
        _cached_numeric_attribute(key, text)
        if len(text) <= 128
        else _parse_numeric_attribute(key, text)
    )


@lru_cache(maxsize=4096)
def _cached_numeric_attribute(key, text):
    return _parse_numeric_attribute(key, text)


def _parse_numeric_attribute(key, text):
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
            "mb": Decimal("0.0009765625"),
            "mib": Decimal("0.0009765625"),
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
            "mb": Decimal("0.0009765625"),
            "mib": Decimal("0.0009765625"),
        },
        "screen_inches": {"": 1, "inch": 1, "inches": 1, "in": 1, '"': 1, "اینچ": 1},
        "refresh_hz": {"": 1, "hz": 1, "هرتز": 1, "khz": 1000, "کیلوهرتز": 1000},
        "case_mm": {"": 1, "mm": 1, "میلیمتر": 1, "cm": 10, "سانتیمتر": 10},
        "pack_count": {"": 1, "pcs": 1, "count": 1, "عدد": 1, "تایی": 1},
        "sim_count": {"": 1, "count": 1, "عدد": 1},
        "main_camera_mp": {"": 1, "mp": 1, "megapixel": 1, "megapixels": 1, "مگاپیکسل": 1},
        "front_camera_mp": {"": 1, "mp": 1, "megapixel": 1, "megapixels": 1, "مگاپیکسل": 1},
        "battery_mah": {"": 1, "mah": 1, "میلیآمپرساعت": 1, "میلیامپرساعت": 1},
    }
    dimension = "storage_gb" if key in _STORAGE_FIELDS else key
    if unit not in units[dimension]:
        raise ValueError(f"Incompatible unit for {key}: {unit}")
    try:
        with localcontext() as context:
            context.prec = max(50, len(match[1]) * 2)
            number = Decimal(re.sub(r"[,\s]", "", match[1])) * units[dimension][unit]
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric attribute: {key}") from exc
    if number < 0 or (number == 0 and key not in _STORAGE_FIELDS) or not number.is_finite():
        raise ValueError(f"Invalid numeric attribute: {key}")
    if number == number.to_integral_value():
        return int(number)
    if key in {"pack_count", "sim_count"}:
        raise ValueError(f"{key} must be a whole number")
    converted = float(number)
    if Decimal(str(converted)) != number:
        raise ValueError(f"Numeric precision cannot be represented safely: {key}")
    return converted


def normalize_attributes(category_slug, attrs):
    if category_slug not in PROFILES:
        raise ValueError("Unknown category")
    if not isinstance(attrs, dict):
        raise ValueError("Attributes must be an object")
    exact = normalize_text(attrs.get("identity_contract")) == EXACT_CONTRACT
    identity_fields = EXACT_FIELDS[category_slug] if exact else PROFILES[category_slug]["identity"]
    result = {}
    for raw_key, value in attrs.items():
        raw_key = normalize_text(raw_key)
        key = ALIASES.get(raw_key, raw_key)
        text = normalize_text(value)
        if value is None or text in UNKNOWN:
            continue
        if key in NUMERIC:
            try:
                normalized = _numeric_attribute(key, text)
            except ValueError:
                # Extra fields were free-form metadata in earlier contracts.
                # Parse valid observations for conflict checks without making
                # unrelated historical metadata invalidate a legacy identity.
                if key in _LEGACY_NUMERIC or (exact and key in identity_fields):
                    raise
                normalized = value if isinstance(value, (bool, dict, list)) else text
        elif key == "gtin":
            normalized = normalize_gtin(value) or text
        elif key == "measurements" and category_slug == "clothing":
            try:
                normalized = _normalize_measurements(value)
            except ValueError:
                if exact:
                    raise
                normalized = value
            if not normalized:
                continue
        elif isinstance(value, bool):
            normalized = value
        elif isinstance(value, (dict, list)):
            if key in identity_fields:
                raise ValueError(f"Identity attribute must be scalar: {key}")
            normalized = value
        else:
            normalized = _EXACT_VALUE_ALIASES.get(key, {}).get(text, text)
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
            if key in {"anc", "copy_playable"}:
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
        for key in EXACT_FIELDS[category_slug]
        if key in left and key in right and left[key] != right[key]
    ]
    # A known replica cannot use an unspecified authenticity as a matching bridge.
    if (left.get("authenticity") == "replica") != (right.get("authenticity") == "replica"):
        conflicts.append("authenticity")
    return sorted(set(conflicts))


def identity_key(category_slug, brand, model, attrs):
    normalized = normalize_attributes(category_slug, attrs)
    fields = (
        EXACT_FIELDS[category_slug]
        if normalized.get("identity_contract") == EXACT_CONTRACT
        else PROFILES[category_slug]["identity"]
    )
    data = [
        category_slug,
        normalize_brand(brand),
        normalize_text(model),
        {key: normalized[key] for key in fields if key in normalized},
    ]
    if normalized.get("identity_conflicts"):
        # Quarantine is a separate revision even when a disputed optional field
        # was already absent. Healthy identities keep their existing keys.
        data.append({"source_identity_conflicts": normalized["identity_conflicts"]})
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
