"""Normalize recorded color labels for filtering without changing SKU identity."""

import re

from catalog.profiles import UNKNOWN, normalize_text

# Only unqualified names with the same ordinary meaning are equivalent. A
# finish, color combination or manufacturer's shade remains its own label.
COLOR_ALIASES = {
    "مشکی": ("مشکی", "سیاه", "black"),
    "سفید": ("سفید", "white"),
    "آبی": ("آبی", "ابی", "blue"),
    "خاکستری": ("خاکستری", "طوسی", "gray", "grey"),
    "بنفش": ("بنفش", "purple"),
    "سبز": ("سبز", "green"),
    "صورتی": ("صورتی", "pink"),
    "قرمز": ("قرمز", "سرخ", "red"),
    "زرد": ("زرد", "yellow"),
    "نارنجی": ("نارنجی", "orange"),
    "قهوه ای": ("قهوه ای", "brown"),
    "نقره ای": ("نقره ای", "silver"),
    "طلایی": ("طلایی", "gold"),
    "کرم": ("کرم", "cream"),
    "بژ": ("بژ", "beige"),
    "سرمه ای": ("سرمه ای", "navy"),
    "زیتونی": ("زیتونی", "olive"),
}
_UNKNOWN_COLORS = UNKNOWN | {
    "-",
    "—",
    "–",
    "any",
    "all",
    "all colors",
    "همه رنگ ها",
    "رنگ بندی متنوع",
}
_ALIASES = {alias: canonical for canonical, aliases in COLOR_ALIASES.items() for alias in aliases}
_COLOR_QUERY = re.compile(
    r"(?<!\w)(?:(?P<label>رنگ)\s*[:：]?\s+)?(?P<color>"
    + "|".join(re.escape(alias) for alias in sorted(_ALIASES, key=len, reverse=True))
    + r")(?!\w)"
)
_SHADE = re.compile(r"\s+(?:روشن|تیره|یخی|صدفی|مات|براق|متالیک|آسمانی|نفتی|دودی)(?!\w)")
_AMBIGUOUS_PREFIX = re.compile(r"(?:^|\s)(?:برند|مدل|نه|بدون|غیر از|به غیر از)\s*$")
_AMBIGUOUS_SUFFIX = re.compile(r"\s*(?:یا\b|و\s*(?:رنگ\s*)?(?:دیگر|متفاوت)\b|[-/])")


def normalize_color(value):
    """Return an exact comparison key; unknown and wildcard labels stay empty."""
    text = re.sub(r"[\u064b-\u0652\u0670]", "", normalize_text(value)).strip()
    if text in _UNKNOWN_COLORS:
        return ""
    for alias, canonical in _ALIASES.items():
        if text.startswith(alias + " ") and _SHADE.fullmatch(text[len(alias) :]):
            return canonical + text[len(alias) :]
    return _ALIASES.get(text, text)


def color_matches(left, right):
    wanted = normalize_color(right)
    return bool(wanted) and normalize_color(left) == wanted


def filter_color(queryset, color, *, field="color"):
    """Scope existing raw database labels without rewriting historical records."""
    if not normalize_text(color):
        return queryset
    wanted = normalize_color(color)
    if not wanted:
        return queryset.none()
    labels = queryset.order_by().values_list(field, flat=True).distinct()
    matched = [label for label in labels if color_matches(label, wanted)]
    return queryset.filter(**{f"{field}__in": matched})


def query_color(text, category=""):
    """Identify one explicit requested color and its span in normalized text.

    Ordinary Persian color words need a known product category; a literal
    «رنگ …» can also introduce an English label. Alternative choices and
    model/brand names remain ordinary query text.
    """
    matches = []
    for match in _COLOR_QUERY.finditer(text):
        label = match["color"]
        if not match["label"] and (not category or label.isascii()):
            continue
        if _AMBIGUOUS_PREFIX.search(text[: match.start()]):
            return "", None
        end = match.end()
        shade = _SHADE.match(text, end)
        if shade:
            end = shade.end()
            label = text[match.start("color") : end]
        if _AMBIGUOUS_SUFFIX.match(text[end:]):
            return "", None
        if end < len(text) and text[end] in ",،":
            end += 1
        matches.append((normalize_color(label), (match.start(), end)))
    return matches[0] if len(matches) == 1 else ("", None)
