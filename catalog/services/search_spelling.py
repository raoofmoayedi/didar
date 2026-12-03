"""Correct one name in a shopping query while preserving all other terms."""

import re
from difflib import get_close_matches
from functools import lru_cache

from django.conf import settings
from django.core.cache import cache

from catalog.colors import COLOR_ALIASES
from catalog.models import CatalogProduct
from catalog.profiles import UNKNOWN, normalize_text
from catalog.services.observed_pricing import public_observed_offers
from catalog.services.query_intent import choose_spelling
from catalog.services.search_aliases import (
    BRAND_GROUPS,
    CATEGORY_ALIASES,
    CATEGORY_TERMS,
    FAMILY_CATEGORIES,
    MODEL_ALIASES,
    SEARCH_BRAND_ALIASES,
    normalize_search_text,
)
from catalog.services.visibility import live_data

_FAMILIES = {name.split()[0] for name in FAMILY_CATEGORIES}
_PREFIXES = (
    set(BRAND_GROUPS)
    | set(CATEGORY_TERMS)
    | {word for term in CATEGORY_TERMS for word in term.split()}
    | {"خرید", "قیمت", "لطفا", "دنبال", "مدل", "برند", "یک", "یه", "من"}
)
_BOUNDARIES = {"برای", "که", "با", "بدون", "زیر", "تا", "غیر", "رنگ", "موجود", "فقط"} | {
    part for group in COLOR_ALIASES.values() for alias in group for part in alias.split()
}
_TOKEN = re.compile(r"[^\W\d_]+|\d+")


@lru_cache(maxsize=24)
def _seed_words(category):
    names = {**CATEGORY_ALIASES, **MODEL_ALIASES, **SEARCH_BRAND_ALIASES}
    for name in CATEGORY_TERMS.keys() | FAMILY_CATEGORIES.keys() | BRAND_GROUPS.keys():
        names.setdefault(name, name)
    output = {}
    for source, target in names.items():
        target = normalize_search_text(target)
        scope = CATEGORY_TERMS.get(target) or FAMILY_CATEGORIES.get(target)
        if category and scope and scope != category:
            continue
        if source.isalpha() and (scope or target in BRAND_GROUPS or target in _FAMILIES):
            output[normalize_text(source)] = target
    return output


def _catalog_words(category):
    key = f"didar:spelling-words:{int(settings.CATALOG_DEMO_ENABLED)}:{category}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    products = CatalogProduct.objects.filter(live_data(), is_active=True)
    offers = public_observed_offers(unlinked_only=True)
    if category:
        products = products.filter(category__slug=category)
        offers = offers.filter(variant__category__slug=category)
    names = {
        name
        for row in products.order_by().values_list("brand", "family__model").distinct()
        for name in row
        if name
    }
    names.update(offers.order_by().values_list("variant__brand", flat=True).distinct())
    words = {
        token: normalize_search_text(token)
        for name in names
        if (token := normalize_text(name)).isalpha() and token not in UNKNOWN
    }
    cache.set(key, words, 180)
    return words


def _one_edit(word, candidate):
    if len(word) == len(candidate):
        changed = [i for i, (a, b) in enumerate(zip(word, candidate, strict=True)) if a != b]
        return len(changed) == 1 or (
            len(changed) == 2
            and changed[1] == changed[0] + 1
            and word[changed[0] : changed[1] + 1] == candidate[changed[0] : changed[1] + 1][::-1]
        )
    short, long = sorted((word, candidate), key=len)
    return len(long) == len(short) + 1 and any(
        short == long[:i] + long[i + 1 :] for i in range(len(long))
    )


def repair_spelling(text, *, category="", use_llm=True, suggestion=None):
    for token in _TOKEN.finditer(text):
        word = token[0]
        if word in _PREFIXES:
            continue
        if (
            not 4 <= len(word) <= 24
            or word in _BOUNDARIES
            or word in _FAMILIES
            or not word.isalpha()
        ):
            break
        words = _seed_words(category)
        if word in words:
            break
        # Keep letter-digit SKUs intact. Persian family names can touch their generation.
        if word.isascii() and text[token.end() : token.end() + 1].isdigit():
            break
        words = _catalog_words(category) | words
        if word in words:
            break
        short_word = len(word) <= 5
        matches = get_close_matches(word, words, n=16, cutoff=0.74 if short_word else 0.79)
        choices = {}
        for candidate in matches:
            if not short_word or _one_edit(word, candidate):
                choices.setdefault(words[candidate], candidate)
        if not choices:
            break
        options = list(choices)[:4]
        proposed = (
            normalize_search_text(suggestion["replacement"])
            if suggestion and suggestion.get("original") == word
            else ""
        )
        if proposed in options:
            return text[: token.start()] + proposed + text[token.end() :], True
        selected = (
            choose_spelling(text, word, [f"{choices[name]} ({name})" for name in options])
            if use_llm
            else None
        )
        if selected == 0:
            return text, use_llm
        if selected is None:
            if len(choices) != 1 or not _one_edit(word, choices[options[0]]):
                return text, use_llm
            selected = 1
        return text[: token.start()] + options[selected - 1] + text[token.end() :], use_llm
    return text, False
