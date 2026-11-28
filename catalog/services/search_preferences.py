"""Search-only preferences backed by listing titles and recorded specifications."""

import re
from dataclasses import dataclass

from catalog.macbook import apple_silicon_chip
from catalog.profiles import normalize_text


@dataclass(frozen=True)
class Criterion:
    key: str
    label: str
    field: str = ""
    value: str | float | bool = ""
    title: re.Pattern | None = None

    def matches(self, specs, title):
        if self.field in (specs.get("identity_conflicts") or ()):
            return False
        actual = specs.get(self.field) if self.field else None
        if isinstance(self.value, bool):
            if isinstance(actual, bool):
                return actual is self.value
        elif isinstance(self.value, (int, float)):
            return type(actual) in (int, float) and actual >= self.value
        elif self.field == "cpu" and apple_silicon_chip(normalize_text(actual)):
            return normalize_text(actual).endswith((" pro", " max"))
        elif actual not in (None, ""):
            return normalize_text(actual) == self.value
        return bool(self.title and self.title.search(title))


def _title(pattern):
    return re.compile(r"(?<!\w)(?:" + pattern + r")(?!\w)")


PREFERENCES = {
    "audio": (
        Criterion(
            "ear_hook",
            "ear hooks that hold earbuds on while running",
            title=_title(r"(?:هندزفری|ایرباد).*?(?:دور\s*گوشی|دور گوش|قلاب)|ear\s*hooks?|قلاب گوش"),
        ),
        Criterion("sports", "intended for sports", title=_title(r"ورزشی|sports?|running")),
        Criterion(
            "wireless",
            "wireless connection",
            "connection",
            "bluetooth",
            _title(r"بلوتوثی|بی سیم|wireless"),
        ),
        Criterion(
            "over_ear",
            "over-ear headphones",
            title=_title(r"over\s*ear|هدفون دور گوشی|هدست دور گوشی"),
        ),
        Criterion(
            "anc", "active noise cancellation (ANC)", "anc", True, _title(r"anc|حذف نویز فعال")
        ),
        Criterion(
            "earbuds",
            "compact in-ear earbuds",
            title=_title(r"هندزفری|ایرباد|ایرپاد|airpods|earbuds|in-ear"),
        ),
    ),
    "phone": (
        Criterion("large_screen", "screen size at least 6 inches", "screen_inches", 6),
        Criterion("ram_4", "RAM at least 4 GB", "ram_gb", 4),
        Criterion("storage_64", "internal storage at least 64 GB", "storage_gb", 64),
        Criterion("network_5g", "5G mobile network", "network", "5g"),
    ),
    "laptop": (
        Criterion("macbook_pro", "MacBook Pro family", title=_title(r"macbook pro|مک[ -]*بوک پرو")),
        Criterion("apple_pro_chip", "Apple Pro or Max processor", "cpu"),
        Criterion("ram_24", "RAM at least 24 GB", "ram_gb", 24),
        Criterion("storage_1tb", "storage at least 1 TB", "storage_gb", 1024),
    ),
    "console": (
        Criterion("disc", "a disc drive", "edition", "disc", _title(r"دیسک[ -]*خور|disc")),
        Criterion("slim", "Slim console edition", title=_title(r"اسلیم|slim")),
        Criterion("storage_1tb", "storage at least 1 TB", "storage_gb", 1024),
    ),
}


def preference_score(item, criteria):
    if not criteria:
        return 0
    title = normalize_text(item.title)
    return sum(
        2 ** (len(criteria) - index - 1)
        for index, criterion in enumerate(criteria)
        if criterion.matches(item.attributes, title)
    )
