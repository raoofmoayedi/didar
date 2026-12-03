from unittest.mock import patch

import pytest
from sklearn.feature_extraction.text import TfidfVectorizer

from catalog.models import (
    CatalogProduct,
    Category,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from catalog.services.search import (
    SEARCH_INDEX_CACHE_SIZE,
    _corpus_index,
    search_products,
    warm_search_catalog,
)


@pytest.fixture(autouse=True)
def empty_search_index_cache():
    _corpus_index.cache_clear()
    yield
    _corpus_index.cache_clear()


@pytest.fixture
def catalog(db):
    category = Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="index-shop", name="Shop")
    source = Source.objects.create(key="index-shop", store=store, base_url="https://shop.example")
    rows = []
    for number, model in enumerate(("Alpha", "Beta"), 1):
        product = CatalogProduct.objects.create(
            category=category,
            title=f"Orion {model} phone",
            brand="orion",
            model=model,
            attributes={"storage_gb": 128, "ram_gb": 8, "package": "standard"},
            identity_key=f"index-{number}",
        )
        page = RetailerProductPage.objects.create(
            source=source,
            external_id=str(number),
            url=f"https://shop.example/{number}",
        )
        variant = RetailerVariant.objects.create(
            page=page,
            external_id="one",
            product=product,
            category=category,
            title=product.title,
            brand=product.brand,
            model=product.model,
            attributes=product.attributes,
            identity_hash=product.identity_key,
        )
        offer = Offer.objects.create(
            variant=variant,
            seller=store,
            price_toman=number * 10_000_000,
            registration="registered",
        )
        rows.append((product, offer))
    return rows


def test_different_queries_reuse_the_fitted_corpus_without_reusing_rankings(catalog):
    original_fit = TfidfVectorizer.fit_transform
    with patch.object(
        TfidfVectorizer, "fit_transform", autospec=True, side_effect=original_fit
    ) as fit:
        alpha = search_products("Alpha", mode="vector")
        beta = search_products("Beta", mode="vector")
    assert fit.call_count == 1
    assert alpha[0].pk == catalog[0][0].pk
    assert beta[0].pk == catalog[1][0].pk


@pytest.mark.parametrize("field", ["title", "brand", "model", "attributes", "category_name"])
def test_searchable_metadata_changes_invalidate_index(catalog, field):
    product = catalog[0][0]
    search_products("Orion")
    if field == "category_name":
        product.category.name = "Smartphones"
        product.category.save(update_fields=["name"])
    else:
        setattr(
            product,
            field,
            {**product.attributes, "storage_gb": 256} if field == "attributes" else "Changed",
        )
        product.save(update_fields=[field])
    search_products("Orion")
    assert _corpus_index.cache_info().misses == 2


def test_product_membership_changes_do_not_reuse_old_index_positions(catalog):
    first, _ = catalog[0]
    second, _ = catalog[1]
    assert len(search_products("Orion")) == 2
    first.is_active = False
    first.save(update_fields=["is_active"])
    assert [product.pk for product in search_products("Orion")] == [second.pk]
    assert _corpus_index.cache_info().misses == 2


def test_cached_text_index_still_reads_current_prices_and_availability(catalog):
    first, first_offer = catalog[0]
    second, _ = catalog[1]
    initial = search_products("Orion", sort="price_asc")
    assert [(p.pk, p.min_price) for p in initial] == [
        (first.pk, 10_000_000),
        (second.pk, 20_000_000),
    ]
    first_offer.price_toman = 30_000_000
    first_offer.save(update_fields=["price_toman"])
    refreshed = search_products("Orion", sort="price_asc")
    assert [(p.pk, p.min_price) for p in refreshed] == [
        (second.pk, 20_000_000),
        (first.pk, 30_000_000),
    ]
    assert [p.pk for p in search_products("Orion", max_price=25_000_000)] == [second.pk]
    first_offer.availability = "out_of_stock"
    first_offer.save(update_fields=["availability"])
    unavailable = search_products("Orion", sort="price_asc")
    assert [(p.pk, p.min_price, p.store_count) for p in unavailable] == [
        (second.pk, 20_000_000, 1),
        (first.pk, None, 0),
    ]
    assert _corpus_index.cache_info().misses == 1


def test_lexical_search_does_not_fit_an_unused_vector_index(catalog):
    assert search_products("Alpha", mode="lexical")[0].pk == catalog[0][0].pk
    assert _corpus_index.cache_info().misses == 0


def test_index_cache_has_small_lru_bound_and_read_only_arrays():
    original_corpus = ("old phone alpha", "old phone beta")
    vectorizer, matrix = _corpus_index(original_corpus)
    with pytest.raises(TypeError):
        vectorizer.vocabulary_["new"] = 0
    with pytest.raises(ValueError):
        matrix.data[0] = 1
    for number in range(SEARCH_INDEX_CACHE_SIZE):
        _corpus_index((f"new corpus {number}",))
    assert _corpus_index.cache_info().currsize == SEARCH_INDEX_CACHE_SIZE
    misses = _corpus_index.cache_info().misses
    _corpus_index(original_corpus)
    assert _corpus_index.cache_info().misses == misses + 1


def test_first_query_reuses_prepared_category_index(catalog):
    warm_search_catalog()
    prepared = _corpus_index.cache_info()
    assert prepared.misses > 0
    results = search_products("Orion", category="phone", mode="vector")
    assert {p.pk for p in results} == {p.pk for p, _ in catalog}
    assert _corpus_index.cache_info().misses == prepared.misses
