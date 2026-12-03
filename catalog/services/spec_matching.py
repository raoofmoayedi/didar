"""Compare verified, typed technical attributes without conflating model variants."""

import math
import re

from catalog.profiles import UNKNOWN, normalize_attributes, normalize_text
from catalog.services.numeric_ranges import OPERATORS, RANGE_FIELDS
from catalog.services.search_registry import BOOLEAN_FIELDS, NUMERIC_SPEC_FIELDS

# Vendor wrappers around a component SKU are not another product model.
# Preserve suffixes (Ti/Super/XT/HX etc.) and reject multiple distinct codes.
_GPU_FAMILIES = "rtx|gtx|mx|rx|adreno|arc"
_GPU_CODE = re.compile(
    rf"(?<!\w)({_GPU_FAMILIES})\s*[- ]?([a-z]?\d{{3,4}})"
    r"(?:\s*[- ]?(ti|super|xtx|xt|m|s)(?!\w))?"
    r"(?:\s+(super)(?!\w))?(?!\w)"
)
_CPU_CODE = re.compile(r"(?<!\w)(\d{3,5}[a-z]{1,3})(?!\w)")
_APPLE_CHIP = re.compile(r"(?<!\w)(m\d{1,2})(?:\s+(pro|max|ultra))?(?!\w)")


def has_gpu_code(text):
    return bool(_GPU_CODE.search(normalize_text(text)))


def component_key(field, value):
    text = normalize_text(value)
    if field == "gpu":
        codes = {
            " ".join(part for part in match.groups() if part) for match in _GPU_CODE.finditer(text)
        }
    elif field == "cpu":
        codes = {
            " ".join(part for part in match.groups() if part)
            for match in _APPLE_CHIP.finditer(text)
        }
        if not codes:
            codes = set(_CPU_CODE.findall(text))
    else:
        return text
    return next(iter(codes)) if len(codes) == 1 else text


def normalized_spec(category, field, value):
    try:
        actual = normalize_attributes(category, {field: value}).get(field)
    except ValueError:
        return None
    if field in NUMERIC_SPEC_FIELDS:
        return actual if type(actual) in (int, float) and math.isfinite(actual) else None
    if field in BOOLEAN_FIELDS:
        return actual if type(actual) is bool else None
    if not isinstance(actual, str) or normalize_text(actual) in UNKNOWN:
        return None
    return component_key(field, actual)


def _gpu_family_match(actual, expected):
    # Family-only queries are intentionally broad. A SKU with a suffix is still
    # exact, and an unknown or conflicting GPU record is not a family match.
    if actual == expected:
        return True
    code = _GPU_CODE.fullmatch(actual)
    if code is not None:
        return code.group(1) == expected
    family = re.fullmatch(
        rf"(?:(?:nvidia|geforce|amd|radeon|intel|qualcomm)\s+)*({_GPU_FAMILIES})",
        actual,
    )
    return family is not None and family.group(1) == expected


def matches_specs(category, attributes, exact, ranges, registry):
    return compile_spec_filters(exact, ranges, registry)(category, attributes)


def compile_spec_filters(exact, ranges, registry):
    """Normalize requested values once, not once per product or seller."""
    if not exact and not ranges:
        return lambda category, attributes: True
    import operator

    rules = {}
    for category, allowed in registry.items():
        checks = []
        for field, value in (exact or {}).items():
            expected = normalized_spec(category, field, value) if field in allowed else None
            if expected is None:
                break
            compare = (
                _gpu_family_match
                if field == "gpu" and re.fullmatch(_GPU_FAMILIES, expected)
                else operator.eq
            )
            checks.append((field, compare, expected))
        else:
            for key, boundary in (ranges or {}).items():
                field, op = RANGE_FIELDS[key]
                if field not in allowed:
                    break
                checks.append((field, OPERATORS[op], boundary))
            else:
                rules[category] = checks

    def matches(category, attributes):
        if category not in rules:
            return False
        for field, compare, expected in rules[category]:
            value = normalized_spec(category, field, attributes.get(field))
            if value is None or not compare(value, expected):
                return False
        return True

    return matches
