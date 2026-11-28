import hashlib
import re
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from types import MappingProxyType

import numpy as np
from django.db.models import Count
from django.utils import timezone
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from catalog.colors import query_color
from catalog.models import BaseProduct, InteractionEvent
from catalog.profiles import (
    BRAND_ALIASES,
    CLOTHING_ATTRIBUTES,
    PROFILES,
    normalize_attributes,
    normalize_text,
)
from catalog.services.model_search import SearchResults, model_query, query_storage
from catalog.services.observed_pricing import observed_price_quotes
from catalog.services.price_display import attach_price_display
from catalog.services.pricing import catalog_price_summaries
from catalog.services.search_aliases import (
    CATEGORY_TERMS,
    FAMILY_CATEGORIES,
    clothing_search_text,
    normalize_search_brand,
    normalize_search_text,
    supplementary_search_text,
)
from catalog.services.source_search import search_source_offers
from catalog.services.visibility import live_data

_BUDGET = re.compile(
    r"(?<!\w)(?:زیر|تا|حداکثر)\s*([\d.,٬٫]+(?:\s+\d{3})*)"
    r"\s*(میلیون|هزار)?(?:\s*(?:تومان|تومن))?"
)
_RAM = re.compile(
    r"(?<!\d)(\d+)\s*(?:گیگ(?:ابایت)?|gb)?\s*رم\b"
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


@lru_cache(maxsize=4)
def _corpus_index(corpus):
    """Reuse only immutable text/index data, never products or offer results.

    Ordered document text is the entire key, so every searchable metadata or
    membership change gets its own index. Four recent corpora bound retention
    when callers use different categories and technical filters.
    """
    vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), max_features=20000)
    matrix = vectorizer.fit_transform(corpus)
    vectorizer.vocabulary_ = MappingProxyType(vectorizer.vocabulary_)
    vectorizer.idf_.setflags(write=False)
    for values in (matrix.data, matrix.indices, matrix.indptr):
        values.setflags(write=False)
    return vectorizer, matrix


def parse_query(query):
    text = normalize_search_text(query)
    result = {}
    for slug, profile in PROFILES.items():
        if normalize_text(profile["name"]) in text:
            result["category"] = slug
    for word, slug in CATEGORY_TERMS.items():
        if re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", text):
            result["category"] = slug
    if "category" not in result:
        for family, slug in sorted(FAMILY_CATEGORIES.items(), key=lambda item: -len(item[0])):
            if re.search(r"(?<!\w)" + re.escape(family) + r"(?!\w)", text):
                result["category"] = slug
                break
    budget = _BUDGET.search(text)
    if budget:
        multiplier = {"میلیون": 1_000_000, "هزار": 1000, None: 1}[budget.group(2)]
        try:
            number = budget.group(1).strip().replace("٬", ",").replace("٫", ".")
            if re.fullmatch(r"(?:\d+|\d{1,3}(?:[,\s]\d{3})+)(?:\.\d+)?", number):
                value = Decimal(re.sub(r"[,\s]", "", number)) * multiplier
                if (
                    value >= 0
                    and value == value.to_integral_value()
                    and value <= 9223372036854775807
                ):
                    result["max_price"] = int(value)
        except (InvalidOperation, ValueError, OverflowError):
            # Invalid free text is not a structured price constraint.
            pass
    ram = _RAM.search(text)
    if ram:
        value = int(ram.group(1) or ram.group(2))
        if value > 0:
            result["ram_gb"] = value
    if result.get("category") == "clothing" and (size := _clothing_size(text)):
        result["size"] = size
    color, _ = query_color(text, result.get("category", ""))
    if color:
        result["color"] = color
    return result


def _query_terms(query, *, color_span=None):
    text = normalize_search_text(query)
    if color_span is not None:
        start, end = color_span
        text = text[:start] + " " + text[end:]
    text = _BUDGET.sub(" ", text)
    text = _RAM.sub(" ", text)
    for alias, brand in sorted(BRAND_ALIASES.items(), key=lambda item: -len(item[0])):
        text = re.sub(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", brand, text)
    stop = {"برای", "خرید", "میخوام", "می", "خواهم", "با", "و", "یک", "به", "قیمت", "تومان"}
    return " ".join(word for word in text.split() if word not in stop)


def search_products(
    query="",
    *,
    category="",
    brand="",
    min_price=None,
    max_price=None,
    mode="hybrid",
    sort="relevance",
    include_source_offers=True,
    **filters,
):
    inferred = parse_query(query)
    category = category or inferred.get("category", "")
    if not category and any(filters.get(key) for key in CLOTHING_ATTRIBUTES):
        category = "clothing"
    inferred_color, color_span = query_color(normalize_search_text(query), category)
    selected_color = filters.get("color") or inferred_color
    if selected_color:
        filters["color"] = selected_color
    max_price = max_price if max_price not in (None, "") else inferred.get("max_price")
    color_budget = bool(selected_color) and any(
        value not in (None, "") for value in (min_price, max_price)
    )
    qs = BaseProduct.objects.filter(live_data(), is_active=True).select_related(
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
        key: filters[key]
        for key in (
            "ram_gb",
            "storage_gb",
            "screen_inches",
            "connectivity",
            "edition",
            *CLOTHING_ATTRIBUTES,
        )
        if filters.get(key) not in (None, "")
    }
    if category != "clothing" and "ram_gb" not in requested and inferred.get("ram_gb"):
        requested["ram_gb"] = inferred["ram_gb"]
    terms = _query_terms(query, color_span=color_span)
    storage = query_storage(terms) if category != "clothing" else None
    if "storage_gb" not in requested and storage is not None:
        requested["storage_gb"] = storage
    clothing_size = _clothing_size(normalize_search_text(query)) if category == "clothing" else ""
    if "size" not in requested and clothing_size:
        requested["size"] = clothing_size
    if requested:
        matching = []
        for product in products:
            try:
                wanted = normalize_attributes(product.category.slug, requested)
            except ValueError:
                continue
            if wanted.keys() == requested.keys() and all(
                product.attributes.get(key) == value for key, value in wanted.items()
            ):
                matching.append(product)
        products = matching
    if clothing_size:
        terms = _CLOTHING_SIZE.sub(" ", terms).strip()
    requested_model = (
        model_query(terms, catalog_brands=[product.brand for product in products])
        if category != "clothing"
        else None
    )
    if requested_model:
        terms = " ".join(requested_model.tokens)
    vector_scores = np.zeros(len(products))
    if products and terms and mode != "lexical":
        corpus = tuple(
            normalize_search_text(
                " ".join([p.title, p.brand, p.model, p.category.name, str(p.attributes)])
            )
            for p in products
        )
        vectorizer, matrix = _corpus_index(corpus)
        vector_scores = cosine_similarity(vectorizer.transform([terms]), matrix).ravel()
    result = []
    summaries = catalog_price_summaries(
        products,
        **{key: filters[key] for key in ("color", "condition", "registration") if filters.get(key)},
    )
    quotes = observed_price_quotes(
        products,
        **{key: filters[key] for key in ("color", "condition", "registration") if filters.get(key)},
    )
    if color_budget:
        # The amount and stock must describe the same selected color offer.
        # Older observations remain available in broad inspection searches.
        quotes = {
            product_id: [
                offer
                for offer in rows
                if offer.is_fresh
                and offer.availability == "in_stock"
                and offer.price_kind == "cash"
            ]
            for product_id, rows in quotes.items()
        }
    for i, product in enumerate(products):
        haystack = normalize_search_text(
            f"{product.title} {product.brand} {product.model} {product.category.name}"
            + (
                " " + clothing_search_text(product.attributes)
                if product.category.slug == "clothing"
                else " " + supplementary_search_text(product.category.slug, product.attributes)
            )
        )
        tokens = terms.split()
        lexical = sum(token in haystack for token in tokens) / max(len(tokens), 1)
        score = (
            lexical
            if mode == "lexical"
            else float(vector_scores[i])
            if mode == "vector"
            else lexical * 0.6 + float(vector_scores[i]) * 0.4
        )
        exact_model = requested_model is not None and requested_model.matches(product)
        if terms and score < 0.09 and not exact_model:
            continue
        summary = summaries.get(product.pk, {"min_price": None, "store_count": 0})
        attach_price_display(product, quotes.get(product.pk, []), summary=summary)
        if filters.get("color") and product.display_price is None:
            continue
        product.rank = score
        if min_price not in (None, "") and (
            product.display_price is None or product.display_price < int(min_price)
        ):
            continue
        if max_price not in (None, "") and (
            product.display_price is None or product.display_price > int(max_price)
        ):
            continue
        result.append(product)
    if sort == "price_asc":
        result.sort(key=lambda p: (p.display_price is None, p.display_price or 0))
    elif sort == "price_desc":
        result.sort(key=lambda p: (p.display_price is None, -(p.display_price or 0)))
    elif sort == "newest":
        result.sort(key=lambda p: p.created_at, reverse=True)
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
        exact = [product for product in result if requested_model.matches(product)]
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
        source_offers = (
            search_source_offers(
                requested_model,
                category=category,
                brand=brand,
                attributes=requested,
                min_price=min_price,
                max_price=max_price,
                sort=sort,
                **filters,
            )
            if include_source_offers
            else []
        )
        output = SearchResults(
            exact,
            model_query=True,
            alternatives=alternatives[:6],
            source_offers=source_offers,
        )
    else:
        output = SearchResults(
            result,
            source_offers=search_source_offers(
                terms=terms,
                category=category,
                brand=brand,
                attributes=requested,
                min_price=min_price,
                max_price=max_price,
                sort=sort,
                **filters,
            )
            if include_source_offers
            else [],
        )
    output.selected_color = selected_color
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
