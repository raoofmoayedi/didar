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

# Long phrases come first; word boundaries protect model identifiers and brands.
_PHRASES = {
    "price_asc": (
        r"از ارزان به گران",
        r"از کمترین قیمت(?: به بیشترین)?",
        r"قیمت (?:پایین|کم)(?: به بالا)?",
        r"(?:ارزان|ارزون)\s*ترین",
        r"(?:ارزان|ارزون)(?:\s*تر)?",
        r"اقتصادی",
        r"cheapest|cheap|lowest price|price low to high",
    ),
    "price_desc": (
        r"از گران به ارزان",
        r"از بیشترین قیمت(?: به کمترین)?",
        r"قیمت (?:بالا|زیاد)(?: به پایین)?",
        r"(?:گران|گرون)\s*ترین",
        r"(?:گران|گرون)(?:\s*تر)?",
        r"most expensive|expensive|highest price|price high to low",
    ),
    "rating": (
        r"(?:بیشترین|بالاترین|بهترین) امتیاز(?: کاربران)?",
        r"امتیاز(?: کاربران)? (?:بالا|خوب|بیشتر)",
        r"با\s*کیفیت(?:\s*ترین)?",
        r"کیفیت بالا",
        r"highest rated|best rated|top rated|high quality",
    ),
    "newest": (r"جدید\s*ترین", r"newest|latest"),
    "popular": (r"محبوب\s*ترین", r"most popular"),
}
_SORT = re.compile(
    r"(?<!\w)(?:"
    + "|".join(f"(?P<{key}>{'|'.join(phrases)})" for key, phrases in _PHRASES.items())
    + r")(?!\w)"
)
_NEGATION = re.compile(r"(?<!\w)(?:نه|غیر|بدون|not|no)\s*$")
_NEGATED_SUFFIX = re.compile(r"^\s*(?:نباش(?:ه|د)|نمی ?خوام|نمی ?خواهم|نه)(?!\w)")
_COMPARISON = re.compile(r"^\s*(?:از|than)\s+(?:\d|صد|هزار|میلیون|میلیارد)")
_ORDER_CUE = re.compile(r"(?<!\w)(?:مرتب|ترتیب|رتبه|امتیاز|ستاره|اولویت|sort|rating|order)(?!\w)")
_ORDER_WORDS = re.compile(
    r"(?<!\w)(?:مرتب(?:\s+(?:کن|بکن|شود|بشه))?|بر اساس|به ترتیب|sort by|order by)(?!\w)"
)
_GENERAL_WORDS = re.compile(
    r"(?<!\w)(?:محصولات|کالاها|نتایج|های|ها|رو|را|نمایش بده|نشون بده)(?!\w)"
)
_QUALITY_SPEC = re.compile(r"^\s+(?:تصویر|صدا|ساخت|دوربین|نمایشگر|صفحه)(?!\w)")


def extract_sort(text, *, use_llm=False):
    """Return the text minus a recognized order, plus a validated sort key."""
    matches = []
    for match in _SORT.finditer(text):
        if (
            _NEGATION.search(text[: match.start()])
            or _NEGATED_SUFFIX.match(text[match.end() :])
            or _COMPARISON.match(text[match.end() :])
            or (match.lastgroup == "rating" and _QUALITY_SPEC.match(text[match.end() :]))
        ):
            continue
        matches.append(match)
    if matches:
        # A user can explicitly override the detected ordering in the UI.
        # If several positive preferences exist, the first is the primary order.
        sort = matches[0].lastgroup
        for match in reversed(matches):
            text = text[: match.start()] + " " + text[match.end() :]
        text = _ORDER_WORDS.sub(" ", text)
        text = _GENERAL_WORDS.sub(" ", text)
        text = normalize_text(text).strip(" ،,")
        return re.sub(r"^(?:و\s+)|(?:\s+و)$", "", text), sort
    if use_llm and _ORDER_CUE.search(text):
        from catalog.services.query_intent import interpret_sort

        intent = interpret_sort(text)
        if intent and _ORDER_CUE.search(intent["phrase"]):
            return normalize_text(text.replace(intent["phrase"], " ", 1)), intent["sort"]
    return text, ""
