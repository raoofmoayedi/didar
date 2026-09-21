"""Explicit search vocabulary, separate from product identity normalization."""

import re

from catalog.profiles import BRAND_ALIASES, normalize_text

MODEL_ALIASES = {
    "آیفون": "iphone",
    "ایفون": "iphone",
    "آی فون": "iphone",
    "ای فون": "iphone",
    "aifon": "iphone",
    "ayfon": "iphone",
    "ayfoon": "iphone",
    "ifon": "iphone",
    "iphon": "iphone",
    "iphone": "iphone",
    "eyfon": "iphone",
    "aيفون": "iphone",
    "گلکسی": "galaxy",
    "گالکسی": "galaxy",
    "galaxi": "galaxy",
    "galaxy": "galaxy",
    "ردمی": "redmi",
    "پوکو": "poco",
    "پرو": "pro",
    "مکس": "max",
    "اولترا": "ultra",
    "پلاس": "plus",
    "نوت": "note",
    "پرومکس": "pro max",
    "promax": "pro max",
}
CATEGORY_ALIASES = {
    "tv": "تلویزیون",
    "television": "تلویزیون",
    "televizion": "تلویزیون",
    "televizyon": "تلویزیون",
    "تلوزیون": "تلویزیون",
    "تلويزيون": "تلویزیون",
    "laptop": "لپ تاپ",
    "laptap": "لپ تاپ",
    "لب تاب": "لپ تاپ",
    "لپتاپ": "لپ تاپ",
    "gooshi": "گوشی",
    "goshi": "گوشی",
    "gushi": "گوشی",
    "phone": "گوشی",
    "smartphone": "گوشی",
    "mobile": "گوشی",
    "mobayl": "گوشی",
    "tablet": "تبلت",
    "monitor": "مانیتور",
    "headphone": "هدفون",
    "headphones": "هدفون",
    "headset": "هدفون",
    "headfon": "هدفون",
    "هندزفری": "هدفون",
    "handsfree": "هدفون",
    "earbuds": "ایرباد",
    "router": "روتر",
    "modem": "مودم",
    "camera": "دوربین",
    "doorbin": "دوربین",
    "console": "کنسول",
    "smartwatch": "ساعت هوشمند",
    "smart watch": "ساعت هوشمند",
}
CATEGORY_TERMS = {
    "تلویزیون": "television",
    "لپ تاپ": "laptop",
    "گوشی": "phone",
    "موبایل": "phone",
    "تبلت": "tablet",
    "مانیتور": "monitor",
    "هدفون": "audio",
    "ایرباد": "audio",
    "دوربین": "camera",
    "کنسول": "console",
    "ساعت هوشمند": "watch",
    "روتر": "network",
    "مودم": "network",
}
_ALIASES = {
    **MODEL_ALIASES,
    **CATEGORY_ALIASES,
    **BRAND_ALIASES,
    "samsong": "samsung",
    "samsoong": "samsung",
    "shaomi": "xiaomi",
    "shiaomi": "xiaomi",
    "اپل": "apple",
    "ال جی": "lg",
}
_ALIASES = {normalize_text(key): value for key, value in _ALIASES.items()}
# Match whole words/phrases, including names touching model digits (aifon13).
# A single substitution prevents replacements from being recursively expanded.
_PATTERN = re.compile(
    r"(?<!\w)(?:"
    + "|".join(re.escape(key) for key in sorted(_ALIASES, key=len, reverse=True))
    + r")(?![^\W\d_])"
)


def normalize_search_text(text):
    return normalize_text(
        _PATTERN.sub(lambda match: " " + _ALIASES[match[0]] + " ", normalize_text(text))
    )
