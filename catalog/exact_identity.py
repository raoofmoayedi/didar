"""Pure, conservative exact-product identity contracts for new catalog decisions."""

import re
from dataclasses import dataclass
from decimal import Decimal

from .profiles import (
    EXACT_CONTRACT,
    EXACT_FIELDS,
    EXACT_REQUIRED,
    identity_key,
    missing_identity,
    normalize_attributes,
    normalize_brand,
    normalize_gtin,
    normalize_text,
)


@dataclass(frozen=True)
class StrictIdentity:
    category: str
    brand: str
    model: str
    attributes: dict
    missing: tuple[str, ...]
    errors: tuple[str, ...]
    key: str | None

    @property
    def eligible(self):
        return self.key is not None


_SIM_COUNTS = {
    "single_physical": 1,
    "dual_physical": 2,
    "physical_esim": 2,
    "dual_esim": 2,
    "esim_only": None,
    "single_sim": 1,
    "dual_sim": 2,
}
_FREE_SIZES = {
    "free",
    "free size",
    "free-size",
    "free_size",
    "one size",
    "onesize",
    "one size fits all",
    "فری سایز",
    "تک سایز",
}
_WILDCARDS = {
    "*",
    "any",
    "all",
    "all sizes",
    "all size",
    "all colors",
    "هر سایز",
    "همه سایزها",
    "همه سایز ها",
    "تمام سایزها",
    "همه رنگ ها",
    "متغیر",
    "تصادفی",
    "انتخاب کنید",
}
_SIZE_TOKEN = r"(?:\d+(?:\.\d+)?|(?:[2-9]xl|x{0,3}s|s|m|x{0,3}l))"
_SIZE_RANGE = re.compile(
    rf"^(?:eu\s+|uk\s+|us\s+)?({_SIZE_TOKEN})\s*(?:[-–—]|تا|to)\s*({_SIZE_TOKEN})$"
)
_RANGE_IN_SIZE = re.compile(rf"(?<!\w){_SIZE_TOKEN}\s*(?:[-–—]|تا|to)\s*{_SIZE_TOKEN}(?!\w)")
_MEASURE_UNIT = r"(?:cm|mm|inches|inch|in|سانتیمتر|سانتی متر|میلیمتر|میلی متر|اینچ)"
_MEASURE_VALUE = re.compile(
    rf"^(\d+(?:\.\d+)?)(?:\s*(?:[-–—]|تا|to)\s*(\d+(?:\.\d+)?))?\s*({_MEASURE_UNIT})?$"
)
_NAMED_MEASURE = re.compile(rf"[^\d:;،,]+[:= ]\s*(\d+(?:\.\d+)?)\s*({_MEASURE_UNIT})(?!\w)")


def _valid_size_range(value):
    if not isinstance(value, str):
        return False
    match = _SIZE_RANGE.fullmatch(value)
    if not match:
        return False
    start, end = match.groups()
    if (
        start[0].isdigit()
        and end[0].isdigit()
        and not start.endswith("xl")
        and not end.endswith("xl")
    ):
        return Decimal(start) < Decimal(end)
    order = (
        "xxxs",
        "xxs",
        "xs",
        "s",
        "m",
        "l",
        "xl",
        "xxl",
        "xxxl",
        "4xl",
        "5xl",
        "6xl",
        "7xl",
        "8xl",
        "9xl",
    )
    aliases = {"2xl": "xxl", "3xl": "xxxl"}
    start, end = aliases.get(start, start), aliases.get(end, end)
    return start in order and end in order and order.index(start) < order.index(end)


def _valid_measurements(value):
    """Recognize explicitly dimensioned selected-option measurements."""
    if isinstance(value, dict):
        if not value:
            return False
        for name, measurement in value.items():
            match = _MEASURE_VALUE.fullmatch(measurement)
            if not match or not re.search(r"[^\W\d_]", name):
                return False
            if Decimal(match[1]) <= 0 or (match[2] and Decimal(match[2]) < Decimal(match[1])):
                return False
            if not match[3] and not re.search(rf"(?:[_\s(]){_MEASURE_UNIT}\)?$", name):
                return False
        return True
    return isinstance(value, str) and any(
        Decimal(match[1]) > 0 for match in _NAMED_MEASURE.finditer(value)
    )


def _required(attrs, fields, missing):
    missing.extend(field for field in fields if field not in attrs)


def _phone_conditions(attrs, missing, errors, *, apple=False):
    _required(attrs, ("network", "sim_configuration", "registration"), missing)
    if attrs.get("network") is not None and attrs["network"] not in {"2g", "3g", "4g", "5g"}:
        errors.append("invalid_network")
    registration = attrs.get("registration")
    if registration is not None and registration not in {"registered", "unregistered"}:
        errors.append("invalid_registration")
    activation = attrs.get("activation")
    if activation is not None and activation not in {"active", "not_active", "not_applicable"}:
        errors.append("invalid_activation")
    configuration = attrs.get("sim_configuration")
    if configuration is not None:
        if configuration not in _SIM_COUNTS:
            errors.append("invalid_sim_configuration")
        elif attrs.get("sim_count") is not None and (
            _SIM_COUNTS[configuration] is not None
            and attrs["sim_count"] != _SIM_COUNTS[configuration]
        ):
            errors.append("conflicting_sim_count")
    if apple:
        _required(attrs, ("activation", "part_number", "region"), missing)
        if activation == "not_applicable":
            errors.append("invalid_apple_activation")
        if configuration in {"single_sim", "dual_sim"}:
            errors.append("ambiguous_apple_sim_configuration")


def _laptop_storage(attrs, missing, errors):
    disk_type = attrs.get("disk_type")
    storage = attrs.get("storage_gb")
    ssd, hdd = attrs.get("ssd_gb"), attrs.get("hdd_gb")
    if disk_type is not None and disk_type not in {"ssd", "hdd", "ssd+hdd", "sshd"}:
        errors.append("invalid_disk_type")
    elif disk_type == "ssd+hdd":
        _required(attrs, ("ssd_gb", "hdd_gb"), missing)
        if (
            ssd is not None
            and hdd is not None
            and (not ssd or not hdd or (storage is not None and ssd + hdd != storage))
        ):
            errors.append("conflicting_storage_components")
    elif disk_type == "ssd":
        if hdd or (ssd is not None and storage is not None and ssd != storage):
            errors.append("conflicting_storage_components")
    elif disk_type == "hdd":
        if ssd or (hdd is not None and storage is not None and hdd != storage):
            errors.append("conflicting_storage_components")
    if attrs.get("gpu_memory_type") != "shared":
        _required(attrs, ("vram_gb",), missing)
    if attrs.get("gpu_memory_type") == "dedicated" and attrs.get("vram_gb") == 0:
        errors.append("conflicting_gpu_memory")


def _clothing_options(attrs, missing, errors):
    if not any(
        attrs.get(field) for field in ("article_number", "style_code", "part_number", "gtin")
    ):
        missing.append("article_identifier")
    size = attrs.get("size")
    size_system = attrs.get("size_system")
    colorway = attrs.get("colorway")
    size_range = attrs.get("size_range")
    measurements = attrs.get("measurements")
    valid_range = _valid_size_range(size_range)
    measured = _valid_measurements(measurements)
    if size_range is not None and not valid_range:
        errors.append("invalid_size_range")
    if measurements is not None and not measured:
        errors.append("invalid_measurements")
    if colorway in _WILDCARDS or (isinstance(colorway, str) and "*" in colorway):
        errors.append("ambiguous_colorway")
    if size in _FREE_SIZES:
        if not measured and not valid_range:
            missing.append("free_size_evidence")
    elif size is not None:
        if size_system == "free_size":
            errors.append("conflicting_size_system")
        label_system = re.match(r"^(eu|uk|us)\s*[- ]?\d", size)
        if label_system and size_system in {"eu", "uk", "us"} and label_system[1] != size_system:
            errors.append("conflicting_size_system")
        if (
            size in _WILDCARDS
            or _RANGE_IN_SIZE.search(size)
            or re.search(r"[/,*]|\s+(?:تا|to)\s+", size)
        ):
            errors.append("ambiguous_size")


def strict_identity(category, brand, model, attrs):
    """Compute a candidate exact identity without making any evidence or membership claim.

    Callers must independently establish the provenance of each supplied observation.
    This function never populates unknown attributes from a title, a price or a
    similar-looking product.
    """
    brand, model = normalize_brand(brand), normalize_text(model)
    normalized = {"identity_contract": EXACT_CONTRACT}
    missing, errors = [], []
    if category not in EXACT_REQUIRED:
        errors.append("unknown_category")
        return StrictIdentity(category, brand, model, normalized, (), tuple(errors), None)
    try:
        normalized.update(
            normalize_attributes(category, {**attrs, "identity_contract": EXACT_CONTRACT})
        )
    except (ValueError, TypeError) as error:
        return StrictIdentity(
            category, brand, model, normalized, (), (f"invalid_attributes: {error}",), None
        )
    normalized["identity_contract"] = EXACT_CONTRACT
    missing.extend(missing_identity(category, brand, model, normalized))
    _required(normalized, EXACT_REQUIRED[category], missing)
    malformed = [
        field
        for field in EXACT_FIELDS[category]
        if field != "measurements"
        and field in normalized
        and isinstance(normalized[field], bool)
        and field not in {"anc", "copy_playable"}
    ]
    if malformed:
        errors.extend(f"invalid_{field}" for field in malformed)
    else:
        if normalized.get("gtin") is not None and not normalize_gtin(normalized["gtin"]):
            errors.append("invalid_gtin")
        if normalized.get("package") in {"bundle", "kit", "باندل", "پک", "ست"}:
            if not (category == "camera" and normalized["package"] == "kit"):
                _required(normalized, ("package_signature",), missing)
        if normalized.get("package_signature") in _WILDCARDS:
            errors.append("ambiguous_package_signature")
        if category == "phone":
            _phone_conditions(
                normalized, missing, errors, apple=brand == "apple" or model.startswith("iphone ")
            )
        elif category == "tablet" and normalized.get("connectivity") not in {None, "wifi"}:
            _phone_conditions(normalized, missing, errors)
        elif category == "laptop":
            _laptop_storage(normalized, missing, errors)
        elif category == "audio" and normalized.get("anc") not in {None, True, False}:
            errors.append("invalid_anc")
        elif category == "watch":
            size = normalized.get("case_mm")
            if size is not None and not 20 <= float(size) <= 65:
                errors.append("invalid_case_size")
            if normalized.get("case_material") in {"metal", "فلز", "فلزی"}:
                errors.append("ambiguous_case_material")
        elif category == "clothing":
            _clothing_options(normalized, missing, errors)
    missing = tuple(dict.fromkeys(missing))
    errors = tuple(dict.fromkeys(errors))
    key = identity_key(category, brand, model, normalized) if not missing and not errors else None
    return StrictIdentity(category, brand, model, normalized, missing, errors, key)
