"""Default public merchandise condition without changing retailer evidence."""

from django.db.models import Q

from catalog.profiles import normalize_text


def public_condition(value):
    value = normalize_text(value)
    return "new" if value in {"", "unknown"} else value


def public_condition_filter(value):
    value = normalize_text(value)
    if value == "new":
        return Q(condition__in=("new", "", "unknown"))
    if value in {"", "unknown"}:
        return Q(pk__in=[])
    return Q(condition=value)
