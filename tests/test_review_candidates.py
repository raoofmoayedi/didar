"""Operator discovery must expose the full catalog without relaxing identity barriers."""

from itertools import count

import pytest

from catalog.models import (
    CatalogProduct,
    Category,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from web.review_candidates import (
    candidate_page,
    candidate_products,
    candidate_row,
    ranked_candidates,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def candidates():
    category = Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="review-source", name="Review source")
    source = Source.objects.create(store=store, key="review-source", adapter="import")
    page = RetailerProductPage.objects.create(
        source=source, external_id="one", url="https://example.com/one"
    )
    attrs = {"storage_gb": 128, "ram_gb": 8, "network": "5g", "package": "standard"}
    variant = RetailerVariant.objects.create(
        page=page,
        external_id="one",
        category=category,
        title="Example Alpha 5G 128GB",
        brand="Example",
        model="Alpha 5G",
        attributes=attrs,
        identity_hash="review-source-revision",
    )
    serial = count(1)

    def product(**changes):
        values = {
            "category": category,
            "title": variant.title,
            "brand": variant.brand,
            "model": variant.model,
            "attributes": dict(attrs),
            "identity_key": f"candidate-{next(serial)}",
        }
        values.update(changes)
        return CatalogProduct.objects.create(**values)

    return variant, product


def test_recommendation_and_search_find_late_candidate_after_previous_pool_limits(candidates):
    variant, make = candidates
    CatalogProduct.objects.bulk_create(
        [
            CatalogProduct(
                category=variant.category,
                title=f"Earlier unrelated phone {index}",
                brand="Example",
                model="Alpha 5G",
                attributes={"storage_gb": 256, "package": "standard"},
                identity_key=f"large-pool-{index}",
            )
            for index in range(2105)
        ]
    )
    target = make()
    rows = ranked_candidates(variant, limit=3)
    assert len(rows) == 3
    assert rows[0]["product"] == target
    assert rows[0]["pair_compatible"]
    assert "احتمال" in rows[0]["ranking_label"]
    assert rows[0]["ranking_score"] > 1  # Heuristic points, not a probability.

    found = candidate_page(variant, query="128GB")
    assert found.paginator.count == 1
    assert found[0]["product"] == target
    all_products = candidate_page(variant, page=106)
    assert all_products.paginator.count == 2106
    assert target in [row["product"] for row in all_products]


@pytest.mark.parametrize("demo_enabled", [False, True])
def test_live_scope_does_not_mix_synthetic_products_even_in_demo_mode(
    candidates, settings, demo_enabled
):
    settings.CATALOG_DEMO_ENABLED = demo_enabled
    variant, make = candidates
    live = make()
    make(is_demo=True)
    make(is_active=False)
    make(category=Category.objects.create(slug="tablet", name="Tablet"))
    assert list(candidate_products(variant)) == [live]
    assert [row["product"] for row in ranked_candidates(variant)] == [live]
    assert [row["product"] for row in candidate_page(variant)] == [live]


def test_demo_variant_never_receives_live_candidates(candidates, settings):
    variant, make = candidates
    make()
    demo = make(is_demo=True)
    variant.page.source.store.is_demo = True
    variant.page.source.store.save(update_fields=["is_demo"])
    settings.CATALOG_DEMO_ENABLED = True
    assert list(candidate_products(variant)) == [demo]
    settings.CATALOG_DEMO_ENABLED = False
    assert not candidate_products(variant).exists()


def test_incompatible_or_missing_identity_is_visible_but_never_marked_compatible(candidates):
    variant, make = candidates
    conflict = make(attributes={**variant.attributes, "ram_gb": 4})
    absent = make(attributes={"storage_gb": 128})
    quarantined = make(attributes={**variant.attributes, "identity_conflicts": ["network"]})
    rows = {row["product"].pk: row for row in candidate_page(variant)}
    assert len(rows) == 3
    assert rows[conflict.pk]["conflicts"] == ["ram_gb"]
    assert rows[absent.pk]["missing_product"] == ["package"]
    assert rows[quarantined.pk]["missing_product"] == ["source_identity_conflict"]
    assert not any(row["pair_compatible"] for row in rows.values())


def test_missing_source_fields_are_not_borrowed_from_candidate(candidates):
    variant, make = candidates
    product = make()
    variant.attributes = {"storage_gb": 128}
    row = candidate_row(variant, product)
    assert row["missing_source"] == ["package"]
    assert not row["pair_compatible"]
    assert "package" not in variant.attributes


@pytest.mark.parametrize("attributes", [{"storage_gb": "not a capacity"}, [128], None])
def test_malformed_legacy_candidate_does_not_break_review(candidates, attributes):
    variant, make = candidates
    product = make()
    product.attributes = attributes
    row = candidate_row(variant, product)
    assert row["invalid_data"]
    assert row["ranking_score"] is None
    assert not row["pair_compatible"]


@pytest.mark.parametrize(
    "title,brand,query",
    [
        ("گوشي كيان ۱۲۸ گيگابايت", "Example", "گوشی کیان 128"),
        ("گوشی کیان 128 گیگابایت", "Example", "گوشي كيان ١٢٨"),
        ("Alpha 5G 128GB", "samsung", "سامسونگ ۱۲۸"),
        ("گوشی‌کیان", "Example", "گوشی کیان"),
    ],
)
def test_search_accepts_persian_arabic_equivalents_without_changing_values(
    candidates, title, brand, query
):
    variant, make = candidates
    target = make(title=title, brand=brand)
    make(title="Unrelated", brand="Other", model="Other")
    result = candidate_page(variant, query=query)
    assert [row["product"] for row in result] == [target]
    target.refresh_from_db()
    assert target.title == title


def test_search_escapes_regex_and_supports_explicit_product_id(candidates):
    variant, make = candidates
    target = make(title="Alpha [pro]")
    make(title="Alpha pro")
    assert [row["product"] for row in candidate_page(variant, query="[pro]")] == [target]
    assert [row["product"] for row in candidate_page(variant, query=f"#{target.pk}")] == [target]
    assert candidate_page(variant, query="#999999999999999999999999").paginator.count == 0


def test_search_reaches_maximum_bigautofield_id_and_rejects_overflow(candidates):
    variant, make = candidates
    target = make(pk=9223372036854775807)
    for query in (
        "#9223372036854775807",
        "9223372036854775807",
        "#۹۲۲۳۳۷۲۰۳۶۸۵۴۷۷۵۸۰۷",
        "#0009223372036854775807",
    ):
        assert [row["product"] for row in candidate_page(variant, query=query)] == [target]
    for query in (
        "#9223372036854775808",
        "9223372036854775808",
        "#99999999999999999999999999999999999999",
        "#0",
    ):
        assert candidate_page(variant, query=query).paginator.count == 0


def test_equal_scores_have_stable_pagination_and_recommendation_order(candidates):
    variant, make = candidates
    products = [make() for _ in range(5)]
    assert [row["product"] for row in ranked_candidates(variant, limit=3)] == products[:3]
    first = candidate_page(variant, per_page=2)
    second = candidate_page(variant, page=2, per_page=2)
    last = candidate_page(variant, page="invalid", per_page=2)
    assert [row["product"] for row in first] == products[:2]
    assert [row["product"] for row in second] == products[2:4]
    assert [row["product"] for row in last] == products[:2]
    assert first.paginator.count == 5
    assert ranked_candidates(variant, limit=0) == []
