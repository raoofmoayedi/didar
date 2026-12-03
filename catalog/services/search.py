import hashlib
import re
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from functools import lru_cache
from types import MappingProxyType

import numpy as np
from django.conf import settings
from django.db.models import Avg, Count, Max, Min
from django.utils import timezone
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from catalog.colors import color_matches, normalize_color, query_color
from catalog.models import BaseProduct, InteractionEvent, ProductRating
from catalog.profiles import (
    BRAND_ALIASES,
    CLOTHING_ATTRIBUTES,
    normalize_text,
)
from catalog.services.llm_search_fields import literal_match
from catalog.services.model_search import (
    SearchResults,
    model_expansion_candidates,
    model_query,
    query_storage,
    smartphone_relevance,
    without_storage,
)
from catalog.services.numeric_ranges import (
    RANGE_FIELDS,
    has_capacity_comparison,
)
from catalog.services.observed_pricing import (
    catalog_summaries_from_quotes,
    observed_price_quotes,
    public_observed_offers,
)
from catalog.services.price_display import attach_price_display
from catalog.services.pricing import current_exact_members
from catalog.services.query_intent import (
    APPEARANCE,
    choose_model_expansion,
    interpret_budget,
    interpret_search_controls,
)
from catalog.services.search_aliases import (
    BRAND_GROUPS,
    CATEGORY_TERMS,
    FAMILY_CATEGORIES,
    SCREEN_MEASUREMENT,
    clothing_search_text,
    normalize_display_query,
    normalize_search_brand,
    normalize_search_text,
    screen_measurement,
    supplementary_search_text,
)
from catalog.services.search_preferences import PREFERENCES, preference_score
from catalog.services.search_registry import BOOLEAN_FIELDS, SPEC_FIELDS, search_registry
from catalog.services.search_spelling import _one_edit, repair_spelling
from catalog.services.sort_intent import extract_sort
from catalog.services.source_search import observed_model_names, search_source_offers
from catalog.services.spec_matching import compile_spec_filters, has_gpu_code
from catalog.services.visibility import public_catalog_products
from catalog.services.visual_search import visual_rank, visual_search

_NUMBER_WORDS = dict(
    zip(
        "یک دو سه چهار پنج شش هفت هشت نه ده یازده دوازده سیزده چهارده پانزده شانزده هفده هجده نوزده بیست سی چهل پنجاه شصت هفتاد هشتاد نود صد دویست سیصد چهارصد پانصد ششصد هفتصد هشتصد نهصد".split(),
        [*range(1, 20), *range(20, 100, 10), *range(100, 1000, 100)],
        strict=True,
    )
)
_WORD_NUMBER = "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True))
_PRICE_NUMBER = (
    rf"[\d.,٬٫]+(?:\s+\d{{3}}(?!\d))*|"
    rf"(?:{_WORD_NUMBER})(?:\s+و\s+(?:{_WORD_NUMBER})){{0,2}}(?:\s+و\s+نیم)?|نیم"
)
_BUDGET = re.compile(
    rf"(?<!\w)(?P<op>زیر|کمتر\s+از|ارزان\s+تر\s+از|تا|حداکثر)\s+"
    rf"(?P<number>{_PRICE_NUMBER})"
    r"\s*(?:(?P<scale>میلیون|میلیارد|هزار)\b\s*(?P<scaled_unit>تومان|تومن|ریال)?"
    r"|(?P<unit>تومان|تومن|ریال)\b)"
)
_MONEY_AMOUNT = re.compile(rf"(?<!\w)(?P<number>{_PRICE_NUMBER})\s*(?P<unit>[^\W\d_]+)")
_MONEY_UNITS = {
    "میلیون": "میلیون",
    "میلیارد": "میلیارد",
    "هزار": "هزار",
    "تومان": "تومان",
    "تومن": "تومان",
    "ریال": "ریال",
}
_PRICE_SCALES = {"هزار": 1000, "میلیون": 1_000_000, "میلیارد": 1_000_000_000}
_PRICE_CURRENCIES = {"تومان", "ریال"}
_IN_STOCK = re.compile(r"(?<!\w)(?:فقط\s+موجود(?:ها|ی)?|در\s+انبار\s+موجود)(?!\w)")
_PURPOSE = re.compile(r"(?<!\w)(?:برای|که)\s+")
_PREFERENCE_NEGATION = re.compile(r"(?<!\w)(?:بدون|غیر از|به جز|یا)(?!\w)")
_BRAND_QUERY = re.compile(
    r"(?<!\w)(?:"
    + "|".join(map(re.escape, sorted(BRAND_GROUPS, key=len, reverse=True)))
    + r")(?!\w)"
)
_GALAXY_PHONE = re.compile(r"(?<!\w)galaxy\s+(?:[asfm]\s*\d{1,3}|z\s+(?:fold|flip))(?!\d)")
_SCREEN_CATEGORIES = {"television", "monitor", "laptop", "tablet", "phone"}
_SMARTPHONE_QUERY = re.compile(
    r"(?<!\w)(?:گوشی(?: موبایل)? هوشمند|تلفن(?: همراه)? هوشمند|smartphone|smart phone)(?!\w)"
)
_RAM = re.compile(
    r"(?<!\d)(\d+)\s*(?:گیگ(?:ابایت)?|gb)?\s*رم\b(?!\s*\d)"
    r"|\bرم\s*(\d+)(?:\s*(?:گیگ(?:ابایت)?|gb))?"
)
_CLOTHING_SIZE = re.compile(r"(?<!\w)سایز\s*[:\-]?\s*(xs|s|m|l|xl|xxl|xxxl|[2-9]xl|\d{1,3})(?!\w)")
_CLOTHING_SIZE_RANGE = re.compile(
    r"\s*(?:تا|یا|و|[-/])\s*(?:xs|s|m|l|xl|xxl|xxxl|[2-9]xl|\d{1,3})(?!\w)"
)


def _clothing_size(text):
    matches = list(_CLOTHING_SIZE.finditer(text))
    if len(matches) == 1 and not _CLOTHING_SIZE_RANGE.match(text, matches[0].end()):
        return matches[0].group(1)
    return ""


SEARCH_INDEX_CACHE_SIZE = 16


@lru_cache(maxsize=SEARCH_INDEX_CACHE_SIZE)
def _corpus_index(corpus):
    """Reuse only immutable text/index data, never products or offer results.

    Ordered document text is the entire key, so every searchable metadata or
    membership change gets its own index. Retain a bounded set of category
    corpora and recent filtered corpora.
    """
    vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), max_features=20000)
    matrix = vectorizer.fit_transform(corpus)
    vectorizer.vocabulary_ = MappingProxyType(vectorizer.vocabulary_)
    vectorizer.idf_.setflags(write=False)
    for values in (matrix.data, matrix.indices, matrix.indptr):
        values.setflags(write=False)
    return vectorizer, matrix


def _search_corpus(products):
    return tuple(
        normalize_search_text(
            " ".join([p.title, p.brand, p.model, p.category.name, str(p.attributes)])
        )
        for p in products
    )


def warm_search_catalog():
    """Prepare content-keyed identity and vector indexes without any user query."""
    products = list(
        BaseProduct.objects.filter(public_catalog_products(), is_active=True)
        .select_related("category")
        .only("pk", "title", "brand", "model", "attributes", "identity_key",
              "category__slug", "category__name")
        .order_by("pk")[:5001]
    )
    if not products or len(products) > 5000:
        return
    current_exact_members(products)
    by_category = {}
    for product in products:
        by_category.setdefault(product.category_id, []).append(product)
    for cohort in [products, *sorted(by_category.values(), key=len, reverse=True)[:8]]:
        corpus = _search_corpus(cohort)
        if any(corpus):
            _corpus_index(corpus)


def _price_number_value(number):
    number = number.replace("٬", ",").replace("٫", ".")
    try:
        if re.fullmatch(r"(?:\d+|\d{1,3}(?:[,\s]\d{3})+)(?:\.\d+)?", number):
            return Decimal(re.sub(r"[,\s]", "", number))
        if number == "نیم":
            return Decimal("0.5")
        whole, half = number.removesuffix(" و نیم"), number.endswith(" و نیم")
        words = [_NUMBER_WORDS[word] for word in whole.split(" و ")]
        if not any(a <= b or a // 10 == b // 10 or a < 20 for a, b in zip(words, words[1:])):
            return Decimal(sum(words)) + (Decimal("0.5") if half else 0)
    except (InvalidOperation, KeyError, ValueError, OverflowError):
        pass
    return None


def _budget_value(match):
    if not match or (value := _price_number_value(match["number"])) is None:
        return None
    value *= _PRICE_SCALES.get(match["scale"], 1)
    if (match["unit"] or match["scaled_unit"]) == "ریال":
        value /= 10
    return value if 0 <= value <= 9223372036854775807 else None


def _simple_budget_match(text):
    """Keep the original upper-limit fallback only for an unambiguous single limit."""
    matches = list(_BUDGET.finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    if re.search(
        rf"(?<!\w)(?:بین|از)\s+(?:{_PRICE_NUMBER})(?:\s+[^\W\d_]+){{0,2}}\s*$",
        text[: match.start()],
    ) or re.search(r"(?<!\w)(?:نباشه|نباشد|نمیخوام)(?!\w)", text[match.end() :]):
        return None
    return match


def _monetary_unit(word, choices):
    """Accept a uniquely identifiable unit, including a single typo or colloquial ending."""
    if word in choices:
        return choices[word]
    variants = {word, word.removesuffix("ه")}
    matches = {
        value
        for spelling, value in choices.items()
        if any(part == spelling or _one_edit(part, spelling) for part in variants)
    }
    return next(iter(matches)) if len(matches) == 1 else ""


def _price_units(suffix):
    """Read only the unit immediately after a quoted number to verify the model's claim."""
    words = re.findall(r"[^\W\d_]+", suffix)
    first = _monetary_unit(words[0], _MONEY_UNITS) if words else ""
    if first in _PRICE_CURRENCIES:
        return 1, first
    if first in _PRICE_SCALES:
        currency = _monetary_unit(words[1], _MONEY_UNITS) if len(words) > 1 else ""
        return _PRICE_SCALES[first], currency if currency in _PRICE_CURRENCIES else ""
    return None, ""


def _price_boundary(amount, *, lower, inclusive):
    if lower:
        if inclusive:
            return int(amount.to_integral_value(rounding=ROUND_CEILING))
        return int(amount.to_integral_value(rounding=ROUND_FLOOR)) + 1
    if inclusive:
        return int(amount.to_integral_value(rounding=ROUND_FLOOR))
    return int(amount.to_integral_value(rounding=ROUND_CEILING)) - 1


def _colloquial_scale(category, number, suffix):
    """Interpret short colloquial toman amounts only when catalog prices disambiguate them."""
    amount = _price_number_value(number)
    if (
        not category or category == "clothing" or amount is None
        or not 0 < amount < 1000
        or not re.match(r"^\s*تومن(?!\w)", suffix)
    ):
        return 1
    prices = public_observed_offers().filter(variant__category__slug=category).aggregate(
        low=Min("price_toman"), high=Max("price_toman")
    )
    low, high = prices["low"], prices["high"]
    if low is None or high is None or amount >= low:
        return 1
    plausible = [scale for scale in (1000, 1000000) if low <= amount * scale <= high]
    return plausible[0] if len(plausible) == 1 else 1


def _price_intent(text, intent=None, *, category=""):
    """The LLM chooses bounds; the backend verifies literal amounts and monetary units."""
    if not settings.SEARCH_LLM_ENABLED or not any(
        _monetary_unit(match["unit"], _MONEY_UNITS) for match in _MONEY_AMOUNT.finditer(text)
    ):
        return None
    if intent is None:
        intent = interpret_budget(text)
    if not intent:
        return None
    literal_limit = _simple_budget_match(text)
    literal_amount = _budget_value(literal_limit)
    phrase = intent["phrase"]
    if not phrase:
        return (text, None, None) if literal_amount is None else None
    prefix, _, suffix = text.partition(phrase)
    if any(
        _monetary_unit(match["unit"], _MONEY_UNITS)
        for fragment in (prefix, suffix)
        for match in _MONEY_AMOUNT.finditer(fragment)
    ):
        return None
    if re.search(rf"(?<!\w)(?:{_PRICE_NUMBER})\s*$", prefix) and phrase.startswith("تا "):
        return None
    numbers = list(re.finditer(rf"(?<!\w)(?:{_PRICE_NUMBER})(?!\w)", phrase))
    bounds = [intent[name] for name in ("lower", "upper") if intent[name] is not None]
    if sorted(match[0] for match in numbers) != sorted(bound["number"] for bound in bounds):
        return None
    # Verify that the quoted phrase did not consume product identity or filters.
    surrounding = re.sub(rf"(?<!\w)(?:{_PRICE_NUMBER})(?!\w)", " ", phrase)
    names = CATEGORY_TERMS.keys() | FAMILY_CATEGORIES.keys() | BRAND_GROUPS.keys()
    if re.search(r"[a-z0-9]", surrounding) or any(
        re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", surrounding) for name in names
    ):
        return None
    if query_color(surrounding, "visual")[0] or re.search(
        r"(?<!\w)(?:نباشه|نباشد|نمیخوام|رم|گیگ|گیگابایت|مدل|سایز|اینچ)(?!\w)",
        surrounding,
    ):
        return None
    units = {}
    colloquial = {}
    for index, match in enumerate(numbers):
        end = numbers[index + 1].start() if index + 1 < len(numbers) else len(phrase)
        suffix = phrase[match.end() : end]
        units[match[0]] = _price_units(suffix)
        if units[match[0]] == (1, "تومان"):
            colloquial[match[0]] = _colloquial_scale(category, match[0], suffix)
    scales = {scale for scale, _ in units.values() if scale is not None}
    currencies = {currency for _, currency in units.values() if currency}
    if not scales:
        return None
    prices = {}
    for name in ("lower", "upper"):
        bound = intent[name]
        if bound is None:
            prices[name] = None
            continue
        scale, currency = units[bound["number"]]
        if scale is None and len(scales) == 1:
            scale = next(iter(scales))
        if not currency:
            if not currencies:
                currency = "تومان"
            elif len(currencies) == 1:
                currency = next(iter(currencies))
        contextual_scale = colloquial.get(bound["number"], 1)
        if (
            (scale != bound["scale"] and not (
                contextual_scale > 1 and contextual_scale == bound["scale"]
            ))
            or {"تومان": "toman", "ریال": "rial"}.get(currency) != bound["currency"]
        ):
            return None
        if contextual_scale > 1:
            scale = contextual_scale
        amount = _price_number_value(bound["number"])
        if amount is None:
            return None
        amount *= scale
        if currency == "ریال":
            amount /= 10
        if not 0 <= amount <= 9223372036854775807:
            return None
        prices[name] = _price_boundary(amount, lower=name == "lower", inclusive=bound["inclusive"])
    if literal_amount is not None and literal_limit[0].strip() == phrase:
        literal_amount *= colloquial.get(literal_limit["number"], 1)
        expected = _price_boundary(
            literal_amount, lower=False, inclusive=literal_limit["op"] in {"تا", "حداکثر"}
        )
        if prices["lower"] is not None or prices["upper"] != expected:
            return None
    return normalize_text(text.replace(phrase, " ", 1)), prices["lower"], prices["upper"]


def parse_query(query):
    return _parse_query(normalize_display_query(query))


def _parse_query(text, *, category="", include_budget=True):
    result = {}
    family_categories = (
        FAMILY_CATEGORIES | {"galaxy": "phone"} if _GALAXY_PHONE.search(text) else FAMILY_CATEGORIES
    )
    for terms in (CATEGORY_TERMS, family_categories):
        categories = {
            slug
            for word, slug in terms.items()
            if re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", text)
        }
        if categories:
            if len(categories) == 1:
                result["category"] = categories.pop()
            break
    if include_budget and (budget := _budget_value(_simple_budget_match(text))) is not None:
        result["max_price"] = int(budget)
    if _IN_STOCK.search(text):
        result["in_stock"] = True
    ram = _RAM.search(text)
    if ram:
        value = int(ram.group(1) or ram.group(2))
        if value > 0:
            result["ram_gb"] = value
    if result.get("category") == "clothing" and (size := _clothing_size(text)):
        result["size"] = size
    if (category or result.get("category")) in _SCREEN_CATEGORIES:
        inches = screen_measurement(text)
        if inches is not None:
            result["screen_inches"] = inches
    color, _ = query_color(text, result.get("category", ""))
    if color:
        result["color"] = color
    return result


def _query_terms(query, *, color_span=None, remove_screen=False):
    text = normalize_search_text(query)
    if color_span is not None:
        start, end = color_span
        text = text[:start] + " " + text[end:]
    text = _BUDGET.sub(" ", text)
    text = _RAM.sub(" ", text)
    text = _IN_STOCK.sub(" ", text)
    if remove_screen:
        text = SCREEN_MEASUREMENT.sub(" ", text)
    for alias, brand in sorted(BRAND_ALIASES.items(), key=lambda item: -len(item[0])):
        text = re.sub(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", brand, text)
    stop = {
        "برای",
        "خرید",
        "میخوام",
        "می",
        "خوام",
        "خواهم",
        "با",
        "و",
        "یک",
        "یه",
        "به",
        "قیمت",
        "تومان",
        "تومن",
        "که",
        "دارای",
        "یکم",
        "من",
        "دنبال",
        "بگرد",
        "پیدا",
        "کن",
        "گردم",
    }
    return " ".join(
        word for word in re.findall(r"[^\W_]+(?:[+./-][^\W_]+)*\+?", text) if word not in stop
    )


def search_products(
    query="",
    *,
    category="",
    brand="",
    min_price=None,
    max_price=None,
    mode="hybrid",
    sort=None,
    include_source_offers=True,
    in_stock=False,
    query_overrides=(),
    **filters,
):
    overrides = frozenset(query_overrides)
    registry = search_registry()
    normalized_query = normalize_display_query(query, category=category)
    controls = (
        interpret_search_controls(normalized_query, category=category) if mode == "hybrid" else {}
    )
    model_filters = controls.get("filters", {})
    model_phrases = controls.get("filter_phrases", {})
    model_range_bases = {RANGE_FIELDS[key][0] for key in model_filters if key in RANGE_FIELDS}
    ranges = {
        key: filters.get(key) if filters.get(key) not in (None, "") else model_filters[key]
        for key in RANGE_FIELDS
        if filters.get(key) not in (None, "") or (key not in overrides and key in model_filters)
    }
    normalized_query, inferred_sort = extract_sort(normalized_query, controls)
    sort = sort or (inferred_sort if "sort" not in overrides else "") or "relevance"
    corrected, _ = repair_spelling(
        normalized_query,
        category=category or model_filters.get("category", ""),
        use_llm=False,
        suggestion=controls.get("correction"),
    )
    if corrected != normalized_query:
        normalized_query = normalize_display_query(corrected, category=category)
    budget_category = category or (
        (model_filters.get("category") or _parse_query(
            normalized_query, include_budget=False
        ).get("category", "")) if "category" not in overrides else ""
    )
    price_intent = (
        _price_intent(normalized_query, controls.get("budget", {}), category=budget_category)
        if mode == "hybrid"
        and (
            min_price in (None, "")
            or max_price in (None, "")
            or overrides & {"min_price", "max_price"}
        )
        else None
    )
    if price_intent is not None:
        normalized_query, lower, upper = price_intent
        if min_price in (None, "") and "min_price" not in overrides:
            min_price = lower
        if max_price in (None, "") and "max_price" not in overrides:
            max_price = upper
    query_without_budget = (
        normalized_query if price_intent and (lower is not None or upper is not None) else None
    )
    # Validated literal model claims are primary. The older parser recovers
    # omitted/rejected claims, including when no model is configured.
    inferred = {
        **_parse_query(normalized_query, category=category, include_budget=price_intent is None),
        **model_filters,
    }
    if not inferred.get("category") and controls.get("product_terms"):
        product_scope = _parse_query(controls["product_terms"], include_budget=False).get(
            "category"
        )
        if product_scope:
            inferred["category"] = product_scope
    for field in model_range_bases | {RANGE_FIELDS[key][0] for key in ranges}:
        inferred.pop(field, None)
    inferred_category = inferred.get("category", "")
    category = category or (inferred_category if "category" not in overrides else "")
    if not brand and "brand" not in overrides:
        brand = model_filters.get("brand", "")
    if "category" in overrides and category != inferred_category:
        for word, slug in CATEGORY_TERMS.items():
            if slug == inferred_category:
                normalized_query = re.sub(
                    r"(?<!\w)" + re.escape(word) + r"(?!\w)", " ", normalized_query
                )
    if "brand" in overrides:
        normalized_query = _BRAND_QUERY.sub(" ", normalized_query)
    if overrides & {"category", "brand"}:
        normalized_query = normalize_text(normalized_query)
    smartphone = category == "phone" and bool(_SMARTPHONE_QUERY.search(normalize_text(query)))
    if not category and any(filters.get(key) for key in CLOTHING_ATTRIBUTES):
        category = "clothing"
    appearance = literal_match(
        normalized_query, controls.get("visual_description")
    ) or APPEARANCE.search(normalized_query)
    inferred_color, color_span = query_color(
        normalized_query, category or inferred_category or ("visual" if appearance else "")
    )
    if not inferred_color and model_filters.get("color"):
        span = literal_match(normalized_query, model_phrases.get("color"))
        if span:
            inferred_color, color_span = model_filters["color"], span.span()
    intent_query = query
    if overrides & {"category", "brand", "color"}:
        intent_query = normalized_query
    if "color" in overrides:
        inferred_color = ""
        if color_span is not None:
            start, end = color_span
            intent_query = normalized_query[:start] + " " + normalized_query[end:]
    if max_price in (None, "") and "max_price" in inferred and "max_price" not in overrides:
        budget = _simple_budget_match(normalized_query)
        value = _budget_value(budget)
        if budget["unit"] == "تومن" and not budget["scale"]:
            value *= _colloquial_scale(category, budget["number"], budget["unit"])
        if budget["op"] in {"تا", "حداکثر"}:
            max_price = int(value.to_integral_value(rounding=ROUND_FLOOR))
        else:
            max_price = int(value.to_integral_value(rounding=ROUND_CEILING)) - 1
    min_price = None if min_price in (None, "") else int(min_price)
    max_price = None if max_price in (None, "") else int(max_price)
    budgeted = min_price is not None or max_price is not None
    in_stock = in_stock or ("in_stock" not in overrides and inferred.get("in_stock", False))
    qs = BaseProduct.objects.filter(public_catalog_products(), is_active=True).select_related(
        "category", "family"
    )
    if category:
        qs = qs.filter(category__slug=category)
    products = list(qs.order_by("pk"))
    if brand:
        products = [
            p for p in products if normalize_search_brand(p.brand) == normalize_search_brand(brand)
        ]
    requested = {
        key: filters.get(key) if filters.get(key) not in (None, "") else inferred[key]
        for key in SPEC_FIELDS
        if filters.get(key) not in (None, "")
        or (key not in overrides and inferred.get(key) not in (None, ""))
    }
    if (
        category != "clothing"
        and "ram_gb" not in requested
        and "ram_gb" not in overrides
        and inferred.get("ram_gb")
    ):
        requested["ram_gb"] = inferred["ram_gb"]
    if "screen_inches" in inferred and "screen_inches" not in overrides:
        requested.setdefault("screen_inches", inferred["screen_inches"])
    remove_screen = "screen_inches" in inferred
    term_text = normalized_query
    if color_span:
        start, end = color_span
        term_text = term_text[:start] + " " + term_text[end:]
    # An already-applied filter need not be repeated as a title keyword.
    # Preserve model-family evidence and every explicit model identifier.
    for field, phrase in model_phrases.items():
        if field == "color" or (
            field not in {"cpu", "gpu"}
            and controls.get("model_phrase")
            and phrase in controls["model_phrase"]
        ):
            continue
        if field in {"category", "brand"}:
            applied = category if field == "category" else brand
            if not applied or (
                re.search(r"\d", phrase)
                or any(
                    re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", phrase)
                    for name in FAMILY_CATEGORIES
                )
            ):
                continue
        elif (
            field not in requested
            and field not in ranges
            and field != "in_stock"
            and field not in overrides
        ):
            continue
        match = literal_match(term_text, phrase)
        if match:
            term_text = term_text[: match.start()] + " " + term_text[match.end() :]
    terms = _query_terms(term_text, remove_screen=remove_screen)
    storage = (
        query_storage(terms)
        if (
            category != "clothing"
            and "storage_gb" not in model_range_bases
            and not has_capacity_comparison(term_text)
        )
        else None
    )
    if "storage_gb" not in requested and "storage_gb" not in overrides and storage is not None:
        requested["storage_gb"] = storage
    if storage is not None:
        terms = without_storage(terms)
    clothing_size = (
        _clothing_size(normalize_search_text(query))
        if "clothing" in {category, inferred_category}
        else ""
    )
    if "size" not in requested and "size" not in overrides and clothing_size:
        requested["size"] = clothing_size
    if requested or ranges:
        matches = compile_spec_filters(requested, ranges, registry)
        products = [
            product for product in products if matches(product.category.slug, product.attributes)
        ]
    if clothing_size:
        terms = _CLOTHING_SIZE.sub(" ", terms).strip()
    requested_model = (
        model_query(
            terms, catalog_brands=[product.brand for product in products], category=category
        )
        if category != "clothing"
        else None
    )
    # Component identifiers left over after an unavailable/invalid LLM
    # response must not masquerade as the model of a whole device.
    if category in {"laptop", "phone", "tablet"} and has_gpu_code(terms):
        requested_model = None
    if requested_model is None and controls.get("model_phrase"):
        match = literal_match(term_text, controls["model_phrase"])
        residual = (
            term_text[: match.start()] + " " + term_text[match.end() :] if match else term_text
        )
        if (
            match
            and not has_gpu_code(controls["model_phrase"])
            and not re.search(r"\d", residual)
            and not re.match(
                r"\s*(?:pro|max|plus|ultra|mini|lite|پرو|مکس|پلاس|اولترا)(?!\w)",
                term_text[match.end() :],
            )
        ):
            requested_model = model_query(_query_terms(controls["model_phrase"]), category=category)
    purpose = literal_match(normalized_query, controls.get("purpose")) or _PURPOSE.search(
        normalized_query
    )
    if requested_model and purpose:
        model_phrase = normalized_query[: purpose.start()]
        _, phrase_color_span = query_color(model_phrase, category)
        requested_model = (
            model_query(
                _query_terms(
                    model_phrase, color_span=phrase_color_span, remove_screen=remove_screen
                ),
                category=category,
            )
            or requested_model
        )
    if requested_model and appearance:
        model_phrase = normalized_query[: appearance.start()]
        _, phrase_color_span = query_color(model_phrase, category)
        visible_model = model_query(
            _query_terms(model_phrase, color_span=phrase_color_span, remove_screen=remove_screen),
            category=category,
        )
        explicit_model = re.search(r"(?<!\w)مدل\s+(\S+)", normalized_query[appearance.end() :])
        requested_model = visible_model or (
            model_query(explicit_model[1], category=category) if explicit_model else None
        )
    if requested_model and requested_model.macbook and not category and "category" not in overrides:
        category = "laptop"
        products = [product for product in products if product.category.slug == category]
    intent = controls
    criteria = ()
    preference_family = None
    if mode == "hybrid" and sort == "relevance" and not requested_model:
        if (
            purpose
            and category in PREFERENCES
            and not _PREFERENCE_NEGATION.search(normalized_query)
        ):
            prefix = normalized_query[: purpose.start()]
            brands = set(_BRAND_QUERY.findall(prefix))
            if len(brands) <= 1 and (
                brand or brands == set(_BRAND_QUERY.findall(normalized_query))
            ):
                options = PREFERENCES[category]
                criteria = tuple(
                    options[i - 1]
                    for i in intent.get("preference_ids", [])
                    if 1 <= i <= len(options)
                )
                if criteria:
                    brand = brand or next(iter(brands), "")
                    families = [
                        family
                        for family, slug in FAMILY_CATEGORIES.items()
                        if slug == category
                        and re.search(r"(?<!\w)" + re.escape(family) + r"(?!\w)", prefix)
                    ]
                    macbook_family = re.search(r"(?<!\w)macbook (?:pro|air)(?!\w)", prefix)
                    family = (
                        macbook_family[0] if macbook_family else max(families, key=len, default="")
                    )
                    if family:
                        preference_family = re.compile(r"(?<!\w)" + re.escape(family) + r"(?!\w)")
    description = intent.get("visual_description", "")
    visual = (
        visual_search(intent_query, description)
        if mode == "hybrid"
        and not requested_model
        and (appearance or inferred_color or description)
        else None
    )
    preferred_color = inferred_color if visual and not filters.get("color") else ""
    selected_color = filters.get("color") or ("" if preferred_color else inferred_color)
    if selected_color:
        filters["color"] = selected_color
    product_terms = _query_terms(intent.get("product_terms", ""))
    if not product_terms and appearance and (words := terms.split()):
        product_terms = words[0]
    product_phrase = (
        re.compile(r"(?<!\w)" + re.escape(product_terms) + r"(?!\w)") if product_terms else None
    )
    if requested_model:

        def matching_source_offers(model):
            if not include_source_offers:
                return []
            return search_source_offers(
                model,
                category=category,
                brand=brand,
                attributes=requested,
                numeric_ranges=ranges,
                registry=registry,
                min_price=min_price,
                max_price=max_price,
                in_stock=in_stock,
                smartphone=smartphone,
                sort=sort,
                **filters,
            )

        exact_model_ids = {p.pk for p in products if requested_model.matches(p)}
        source_model_offers = matching_source_offers(requested_model)
        if not exact_model_ids and not source_model_offers and not requested_model.macbook:
            model_names = [(p.brand, p.model) for p in products]
            if include_source_offers:
                model_names.extend(
                    observed_model_names(requested_model, category=category, brand=brand)
                )
            expansions = model_expansion_candidates(requested_model, model_names)
            choice = 1 if len(expansions) == 1 else None
            if 2 <= len(expansions) <= 6 and mode == "hybrid" and controls:
                choice = choose_model_expansion(
                    query, [f"{item.brand}: {' '.join(item.tokens)}" for item in expansions]
                )
            if choice and 1 <= choice <= len(expansions):
                requested_model = expansions[choice - 1]
                exact_model_ids = {p.pk for p in products if requested_model.matches(p)}
                source_model_offers = matching_source_offers(requested_model)
        terms = " ".join(requested_model.tokens)
        products = [p for p in products if p.pk in exact_model_ids or requested_model.related(p)]
    else:
        exact_model_ids = set()
    vector_scores = np.zeros(len(products))
    if products and terms and mode != "lexical":
        corpus = _search_corpus(products)
        vectorizer, matrix = _corpus_index(corpus)
        vector_scores = cosine_similarity(vectorizer.transform([terms]), matrix).ravel()
    # Lexical/model relevance does not depend on the offers. Reject products
    # that cannot match the text before validating their full price cohorts.
    # Visual queries retain candidates whose images could rescue a text miss.
    ranked_text = []
    tokens = terms.split()
    for i, product in enumerate(products):
        form_factor = smartphone_relevance(product) if smartphone else 0
        if form_factor is None:
            continue
        haystack = (
            normalize_search_text(
                f"{product.title} {product.brand} {product.model} {product.category.name}"
                + (
                    " " + clothing_search_text(product.attributes)
                    if product.category.slug == "clothing"
                    else " " + supplementary_search_text(product.category.slug, product.attributes)
                )
            )
            if tokens or product_phrase or (criteria and preference_family)
            else ""
        )
        if criteria and (
            (brand and normalize_search_brand(product.brand) != normalize_search_brand(brand))
            or (preference_family and not preference_family.search(haystack))
        ):
            continue
        preference = preference_score(product, criteria)
        lexical = sum(token in haystack for token in tokens) / max(len(tokens), 1)
        phrase_hit = product_phrase and product_phrase.search(haystack)
        if phrase_hit:
            lexical = min(1, lexical + 0.15)
        score = (
            lexical
            if mode == "lexical"
            else float(vector_scores[i])
            if mode == "vector"
            else lexical * 0.6 + float(vector_scores[i]) * 0.4
        )
        exact_model = product.pk in exact_model_ids
        priority_match = criteria and preference >= 2 ** (len(criteria) - 1)
        if not visual and (
            (not category and product_phrase and not phrase_hit)
            or (terms and score < 0.09 and not exact_model and not priority_match)
        ):
            continue
        ranked_text.append(
            (product, form_factor, preference, phrase_hit, score, exact_model, priority_match)
        )
    products = [row[0] for row in ranked_text]
    result = []
    offer_filters = {
        key: filters[key] for key in ("color", "condition", "registration") if filters.get(key)
    }
    quotes = observed_price_quotes(
        products,
        include_provisional=not (query or budgeted or in_stock),
        **offer_filters,
    )
    summaries = catalog_summaries_from_quotes(
        products,
        quotes,
        min_price=min_price,
        max_price=max_price,
        **{**offer_filters, **({"color": preferred_color} if preferred_color else {})},
    )
    if budgeted or in_stock:
        # All hard constraints must hold on the same current, linked offer.
        quotes = {
            product_id: [
                offer
                for offer in rows
                if offer.is_fresh
                and offer.availability == "in_stock"
                and (
                    not budgeted
                    or offer.price_kind == "cash"
                    and (min_price is None or offer.price_toman >= min_price)
                    and (max_price is None or offer.price_toman <= max_price)
                )
            ]
            for product_id, rows in quotes.items()
        }
    rejected_colors = set()
    if preferred_color:
        for pk, rows in quotes.items():
            known_matches = [offer for offer in rows if color_matches(offer.color, preferred_color)]
            quotes[pk] = known_matches or [
                offer for offer in rows if not normalize_color(offer.color)
            ]
            if rows and not quotes[pk]:
                rejected_colors.add(pk)
    empty_summary = {"min_price": None, "store_count": 0}
    eligible_products = [
        product
        for product in products
        if product.pk not in rejected_colors
        and (quotes.get(product.pk) or not (budgeted or in_stock or selected_color))
    ]
    photo_candidates = {}
    if visual:
        for product in eligible_products:
            rows = quotes.get(product.pk, [])
            photo_candidates[product.pk] = {
                offer.variant.image_url: (
                    1 if not preferred_color or offer.variant.image_color_confirmed else 0.85
                )
                for offer in rows
                if offer.variant.image_url
            }
            # The canonical photo describes the product generally, not a specific offer.
            if product.image_url:
                photo_candidates[product.pk].setdefault(product.image_url, 0.85)
    visual_scores = (
        visual.scores(url for images in photo_candidates.values() for url in images)
        if visual
        else {}
    )
    eligible_ids = {product.pk for product in eligible_products}
    for (
        product,
        form_factor,
        preference,
        phrase_hit,
        score,
        exact_model,
        priority_match,
    ) in ranked_text:
        if product.pk not in eligible_ids:
            continue
        similarity = max(
            (
                visual_scores.get(url, 0) * weight
                for url, weight in photo_candidates.get(product.pk, {}).items()
            ),
            default=0,
        )
        rows = quotes.get(product.pk, [])
        confirmed_color = bool(preferred_color) and any(
            color_matches(offer.color, preferred_color) for offer in rows
        )
        if preferred_color and not (confirmed_color or similarity):
            continue
        if not category and product_phrase and not (phrase_hit or similarity):
            continue
        if terms and score < 0.09 and not exact_model and not similarity and not priority_match:
            continue
        summary = summaries.get(product.pk, empty_summary)
        if (budgeted or in_stock or preferred_color) and not any(
            offer.pk == summary.get("offer_id") for offer in rows
        ):
            summary = empty_summary
        attach_price_display(product, rows, summary=summary)
        if settings.CATALOG_HIDE_UNPRICED and product.display_price is None:
            continue
        if filters.get("color") and product.display_price is None:
            continue
        product.matched_search_color = preferred_color if confirmed_color else ""
        product.rank = visual_rank(score, similarity) + (0.35 if confirmed_color else 0)
        product.rank += 0.25 * form_factor
        product.rank += preference
        result.append(product)
    if sort == "price_asc":
        result.sort(key=lambda p: (p.display_price is None, p.display_price or 0))
    elif sort == "price_desc":
        result.sort(key=lambda p: (p.display_price is None, -(p.display_price or 0)))
    elif sort == "newest":
        result.sort(key=lambda p: p.created_at, reverse=True)
    elif sort == "rating":
        ratings = {
            row["product_id"]: (row["average"], row["count"])
            for row in ProductRating.objects.filter(product_id__in=[p.pk for p in result])
            .values("product_id")
            .annotate(average=Avg("score"), count=Count("pk"))
        }
        for product in result:
            product.average_rating, product.rating_count = ratings.get(product.pk, (None, 0))
        result.sort(
            key=lambda p: (
                p.average_rating is None,
                -(p.average_rating or 0),
                -p.rating_count,
                -p.rank,
                p.pk,
            )
        )
    elif sort == "popular":
        counts = dict(
            InteractionEvent.objects.filter(day__gte=timezone.localdate() - timedelta(days=30))
            .values_list("product_id")
            .annotate(count=Count("id"))
        )
        result.sort(key=lambda p: (p.display_price is None, p.is_demo, -counts.get(p.pk, 0)))
    else:
        result.sort(key=lambda p: (-p.rank, p.display_price is None, p.is_demo, p.title))
    if requested_model:
        exact = [product for product in result if product.pk in exact_model_ids]
        exact_ids = {product.pk for product in exact}
        categories = {product.category_id for product in exact}
        alternatives = [
            product
            for product in result
            if product.pk not in exact_ids
            and requested_model.related(product)
            and (not categories or product.category_id in categories)
        ]
        if sort == "relevance":
            alternatives.sort(key=requested_model.alternative_rank)
        output = SearchResults(
            exact,
            model_query=True,
            alternatives=alternatives[:6],
            source_offers=source_model_offers,
        )
    else:
        output = SearchResults(
            result,
            source_offers=search_source_offers(
                terms=terms,
                category=category,
                brand=brand,
                attributes=requested,
                numeric_ranges=ranges,
                registry=registry,
                min_price=min_price,
                max_price=max_price,
                in_stock=in_stock,
                smartphone=smartphone,
                preferred_color=preferred_color,
                product_terms=product_terms,
                criteria=criteria,
                preference_family=preference_family,
                visual=visual,
                sort=sort,
                **filters,
            )
            if include_source_offers
            else [],
        )
    output.selected_color = selected_color
    output.effective_sort = sort
    output.requires_current_price = budgeted
    output.search_filters = {
        key: value
        for key, value in {
            "category": category,
            "brand": brand or (requested_model.brand if requested_model else ""),
            "min_price": min_price,
            "max_price": max_price,
            "in_stock": in_stock,
            **requested,
            **ranges,
            "color": selected_color or preferred_color,
            "sort": sort if sort != "relevance" else "",
        }.items()
        if value is not None and value != "" and (value is not False or key in BOOLEAN_FIELDS)
    }
    output.color_is_preference = bool(preferred_color)
    output.model_label = " ".join(requested_model.tokens) if requested_model else ""
    output.query_without_budget = query_without_budget
    return output


def record_interaction(request, product, kind):
    if kind not in {"view", "click"}:
        raise ValueError("Unsupported interaction")
    if not request.session.session_key:
        request.session.create()
    session_hash = hashlib.sha256(request.session.session_key.encode()).hexdigest()
    return InteractionEvent.objects.get_or_create(
        product=product, kind=kind, session_hash=session_hash, day=timezone.localdate()
    )[0]
