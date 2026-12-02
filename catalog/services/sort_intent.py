"""Interpret ordering requests without turning vague preferences into filters."""

import re

from catalog.profiles import normalize_text

SORT_CHOICES = (
    ("relevance", "مرتبط‌ترین"),
    ("price_asc", "ارزان‌ترین"),
    ("price_desc", "گران‌ترین"),
    ("rating", "بیشترین امتیاز کاربران"),
    ("newest", "جدیدترین"),
    ("popular", "محبوب‌ترین"),
)


def extract_sort(text, intent):
    """Remove only the validated literal phrase selected by the model."""
    if not intent or not intent.get("sort") or not intent.get("sort_phrase"):
        return text, ""
    phrase = intent["sort_phrase"]
    match = re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", text)
    if not match:
        return text, ""
    return normalize_text(text[: match.start()] + " " + text[match.end() :]), intent["sort"]
