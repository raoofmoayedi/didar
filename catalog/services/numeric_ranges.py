"""Executable bounds for observed numeric product specifications."""

import math
import operator
import re

from catalog.profiles import normalize_attributes
from catalog.services.search_registry import NUMERIC_SPEC_FIELDS

NUMERIC_FIELDS = NUMERIC_SPEC_FIELDS
OPERATORS = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le}
RANGE_FIELDS = {f"{field}_{op}": (field, op) for field in NUMERIC_FIELDS for op in OPERATORS}
_COMPARATORS = {
    "gte": r"(?:حداقل|دست کم|کمینه|at least|>=)",
    "lte": r"(?:حداکثر|نهایتا|بیشینه|at most|<=)",
    "gt": r"(?:بیشتر(?:\s+از)?|بالاتر(?:\s+از)?|بالای|greater than|over|>)",
    "lt": r"(?:کمتر(?:\s+از)?|پایین تر(?:\s+از)?|زیر|less than|under|<)",
}


def explicit_operator(phrase):
    """Check literal comparator evidence; do not infer filters from it."""
    for op, pattern in _COMPARATORS.items():
        if re.search(r"(?<!\w)" + pattern + r"\s*\d", phrase):
            return op
    return ""


def trailing_operator(prefix):
    return any(
        re.search(r"(?<!\w)" + pattern + r"\s*$", prefix) for pattern in _COMPARATORS.values()
    )


def has_capacity_comparison(text):
    return any(
        re.search(
            r"(?<!\w)"
            + pattern
            + r"\s*\d+(?:[.٫]\d+)?\s*(?:گیگ(?:ابایت)?|gb|tb|ترا(?:بایت)?)(?!\w)",
            text,
        )
        for pattern in _COMPARATORS.values()
    )


def matches_numeric_ranges(category, attributes, ranges):
    if not ranges:
        return True
    try:
        actual = normalize_attributes(category, attributes)
    except ValueError:
        return False
    for key, boundary in ranges.items():
        field, op = RANGE_FIELDS[key]
        value = actual.get(field)
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or not OPERATORS[op](value, boundary)
        ):
            return False
    return True
