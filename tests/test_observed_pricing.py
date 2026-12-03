"""Recorded prices remain visible without promotion into verified matches."""

from datetime import timedelta

import pytest
from django.utils import timezone

from catalog.models import (
    CatalogProduct,
    Category,
    MatchDecision,
    MatchLabel,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    ReviewTask,
    Source,
    Store,
)
from catalog.services.observed_pricing import (
    catalog_summaries_from_quotes,
    observed_price_quotes,
    observed_price_summary,
    public_observed_offers,
)
from catalog.services.pricing import (
    catalog_price_summaries,
    eligible_observed_quotes,
    eligible_offers,
    price_summary,
    summarize_offer_rows,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def observed_market(settings):
    settings.CATALOG_DEMO_ENABLED = False
    settings.PRICE_MAX_AGE_HOURS = 48
    now = timezone.now()
    category = Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(name="Synthetic merchant", slug="observed-merchant")
    source = Source.objects.create(
        store=store, key="observed-source", base_url="https://shop.example"
    )
    product = CatalogProduct.objects.create(
        category=category,
        title="Samsung Test 128 GB",
        brand="samsung",
        model="test",
        attributes={"storage_gb": 128, "ram_gb": 8, "package": "standard"},
        identity_key="observed-product",
    )
    page = RetailerProductPage.objects.create(
        source=source, external_id="page", url="https://shop.example/p"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        external_id="sku",
        category=category,
        title=product.title,
        brand=product.brand,
        model=product.model,
        attributes=product.attributes,
        identity_hash=product.identity_key,
        product=product,
        status="matched",
    )
    offer = Offer.objects.create(
        variant=variant,
        seller=store,
        price_toman=20_000_000,
        registration="registered",
        color="black",
        last_seen_at=now,
    )
    return {
        "product": product,
        "variant": variant,
        "offer": offer,
        "page": page,
        "source": source,
        "store": store,
        "now": now,
    }


def replacement(market, *, status="review", revision=2):
    previous = market["variant"]
    previous.is_current = False
    previous.save(update_fields=["is_current"])
    variant = RetailerVariant.objects.create(
        page=previous.page,
        external_id=previous.external_id,
        revision=revision,
        category=previous.category,
        title=previous.title,
        brand=previous.brand,
        model=previous.model,
        attributes={"storage_gb": 128, "ram_gb": 8},
        identity_hash=f"replacement-{revision}",
        status=status,
    )
    offer = Offer.objects.create(
        variant=variant,
        seller=market["store"],
        price_toman=21_000_000,
        registration="unknown",
        color="black",
        last_seen_at=market["now"],
    )
    return variant, offer


def quotes(market, **filters):
    return observed_price_quotes([market["product"]], now=market["now"], **filters)[
        market["product"].pk
    ]


def test_direct_current_quote_preserves_verified_price_policy(observed_market):
    item = quotes(observed_market)[0]
    assert item.pk == observed_market["offer"].pk
    assert item.observed_product_id == observed_market["product"].pk
    assert item.match_confirmed and not item.is_provisional
    assert item.is_fresh and not item.is_stale and item.comparison_eligible
    assert price_summary(observed_market["product"])["min_price"] == item.price_toman


def test_validated_observation_cohort_matches_database_comparison_filters(observed_market):
    product = observed_market["product"]
    now = observed_market["now"]
    replacement(observed_market)  # A prior assignment is visible but never comparable.
    for index, changes in enumerate(
        (
            {"registration": "registered", "color": "black"},
            {"registration": "unknown", "color": "مشکی"},
            {"registration": "unregistered", "color": "white"},
            {"condition": "used", "color": "black"},
            {"availability": "out_of_stock"},
            {"last_seen_at": now - timedelta(days=5)},
            {"price_kind": "installment"},
        )
    ):
        variant = RetailerVariant.objects.create(
            page=observed_market["page"],
            external_id=f"cohort-{index}",
            category=product.category,
            title=product.title,
            brand=product.brand,
            model=product.model,
            attributes=product.attributes,
            identity_hash=f"cohort-{index}",
            product=product,
        )
        Offer.objects.create(
            variant=variant,
            seller=observed_market["store"],
            price_toman=1000 + index,
            **{"last_seen_at": now, "registration": "registered", **changes},
        )
    observed = quotes(observed_market)
    assert any(offer.is_provisional for offer in observed)
    for filters in (
        {},
        {"registration": "any"},
        {"registration": "unknown"},
        {"registration": "unregistered"},
        {"condition": "used"},
        {"color": "مشکی"},
        {"color": "white", "registration": "any"},
    ):
        expected = list(eligible_offers(product, **filters))
        actual = eligible_observed_quotes(product, observed, **filters)
        assert [offer.pk for offer in actual] == [offer.pk for offer in expected]
        summary = summarize_offer_rows(actual)
        reference = price_summary(product, **filters)
        assert {key: value for key, value in summary.items() if key != "offers"} == {
            key: value for key, value in reference.items() if key != "offers"
        }


def test_reusing_live_quotes_preserves_comparison_summary_filters(observed_market):
    product = observed_market["product"]
    for index, changes in enumerate(
        (
            {"price_toman": 10_000_000, "registration": "unknown"},
            {"price_toman": 15_000_000, "color": "white"},
            {"price_toman": 5_000_000, "last_seen_at": observed_market["now"] - timedelta(days=5)},
            {"price_toman": 6_000_000, "availability": "out_of_stock"},
            {"price_toman": 7_000_000, "price_kind": "installment"},
            {"price_toman": 8_000_000, "condition": "used"},
        )
    ):
        variant = RetailerVariant.objects.create(
            page=observed_market["page"],
            external_id=f"summary-{index}",
            category=product.category,
            title=product.title,
            brand=product.brand,
            model=product.model,
            attributes=product.attributes,
            identity_hash=f"summary-{index}",
            product=product,
        )
        Offer.objects.create(
            variant=variant,
            seller=observed_market["store"],
            **{
                **{
                    "registration": "registered",
                    "color": "black",
                    "last_seen_at": observed_market["now"],
                    "merchant_name": f"seller-{index}",
                },
                **changes,
            },
        )
    observed = observed_price_quotes([product], now=observed_market["now"])
    for filters in (
        {},
        {"color": "مشکی"},
        {"color": "white"},
        {"registration": "any"},
        {"registration": "unknown"},
        {"registration": "registered"},
        {"condition": "used"},
        {"max_price": 12_000_000},
        {"min_price": 16_000_000},
        {"max_price": 4_000_000},
    ):
        assert catalog_summaries_from_quotes(
            [product], observed, **filters
        ) == catalog_price_summaries([product], **filters)


@pytest.mark.parametrize("status", ["review", "unmatched", "rejected"])
def test_missing_package_quote_needs_no_review_or_approval_and_does_not_relink(
    observed_market, status
):
    variant, offer = replacement(observed_market, status=status)
    assert not ReviewTask.objects.exists()
    item = quotes(observed_market)[0]
    assert item.pk == offer.pk and item.price_toman == 21_000_000
    assert item.is_provisional and not item.match_confirmed and not item.comparison_eligible
    assert item.is_fresh and not item.is_stale
    assert price_summary(observed_market["product"])["min_price"] is None
    variant.refresh_from_db()
    assert variant.product_id is None and variant.status == status and not variant.human_verified
    assert "package" not in variant.attributes
    assert not MatchDecision.objects.exists() and not ReviewTask.objects.exists()


@pytest.mark.parametrize(
    ("label", "is_active", "current_revision", "visible"),
    [
        ("different", True, True, False),
        ("different", False, True, True),
        ("different", True, False, True),
        ("unsure", True, True, True),
        ("same", True, True, True),
    ],
)
def test_only_active_rejection_of_exact_current_pair_blocks_provisional_association(
    observed_market, label, is_active, current_revision, visible
):
    variant, offer = replacement(observed_market)
    MatchLabel.objects.create(
        variant=variant if current_revision else observed_market["variant"],
        product=observed_market["product"],
        label=label,
        is_active=is_active,
    )
    result = quotes(observed_market)
    assert bool(result) is visible
    if visible:
        assert result[0].pk == offer.pk
    # A known mismatch forbids this product claim, not the merchant's raw quote.
    assert list(public_observed_offers(now=observed_market["now"])) == [offer]


@pytest.mark.parametrize("provisional", [False, True])
def test_rejecting_unrelated_candidate_does_not_hide_current_price(observed_market, provisional):
    variant, offer = (
        replacement(observed_market)
        if provisional
        else (observed_market["variant"], observed_market["offer"])
    )
    other = CatalogProduct.objects.create(
        category=observed_market["product"].category,
        title="Unrelated candidate",
        brand="other",
        model="unrelated",
        identity_key="rejected-unrelated-candidate",
    )
    MatchLabel.objects.create(variant=variant, product=other, label="different")
    assert quotes(observed_market)[0].pk == offer.pk


@pytest.mark.parametrize(
    "changes",
    [
        {"availability": "out_of_stock"},
        {"availability": "unknown"},
        {"availability": "discontinued"},
        {"price_kind": "installment"},
        {"price_kind": "unknown"},
        {"condition": "used"},
        {"registration": "unknown"},
    ],
)
def test_positive_observation_conditions_are_not_approval_or_comparison_gates(
    observed_market, changes
):
    Offer.objects.filter(pk=observed_market["offer"].pk).update(**changes)
    item = quotes(observed_market)[0]
    assert item.price_toman == 20_000_000
    assert not item.comparison_eligible
    assert all(getattr(item, field) == value for field, value in changes.items())


def test_observed_unspecified_condition_uses_public_new_default(observed_market):
    Offer.objects.filter(pk=observed_market["offer"].pk).update(condition="unknown")
    offer = quotes(observed_market, condition="new")[0]
    assert offer.condition == "unknown"
    assert offer.public_condition == "new"
    assert offer.comparison_eligible


@pytest.mark.parametrize(
    ("delta", "visible", "stale"),
    [
        (-timedelta(hours=48), True, False),
        (-timedelta(hours=49), True, True),
        (timedelta(minutes=5), True, False),
        (timedelta(minutes=6), False, False),
    ],
)
def test_old_amounts_are_labelled_stale_and_invalid_future_observations_are_excluded(
    observed_market, delta, visible, stale
):
    offer = observed_market["offer"]
    stamp = observed_market["now"] + delta
    Offer.objects.filter(pk=offer.pk).update(last_seen_at=stamp)
    result = quotes(observed_market)
    assert bool(result) == visible
    if visible:
        assert result[0].price_toman == offer.price_toman
        assert result[0].last_seen_at == stamp
        assert result[0].is_stale == stale and result[0].is_fresh != stale
        assert result[0].comparison_eligible != stale


@pytest.mark.parametrize("amount", [None, 0])
def test_missing_or_zero_price_is_not_replaced_with_retired_amount(observed_market, amount):
    _, offer = replacement(observed_market)
    Offer.objects.filter(pk=offer.pk).update(price_toman=amount)
    assert quotes(observed_market) == []
    assert not public_observed_offers(now=observed_market["now"]).exists()


@pytest.mark.parametrize(
    "mismatch",
    [
        "storage",
        "package",
        "brand",
        "model",
        "category",
        "conflict_evidence",
        "replica",
        "page_replica",
        "malformed_attributes",
    ],
)
def test_known_identity_contradictions_block_provisional_product_association(
    observed_market, mismatch
):
    variant, _ = replacement(observed_market)
    if mismatch == "storage":
        variant.attributes["storage_gb"] = 256
    elif mismatch == "package":
        variant.attributes["package"] = "bundle"
    elif mismatch == "brand":
        variant.brand = "other"
    elif mismatch == "model":
        variant.model = "different"
    elif mismatch == "category":
        variant.category = Category.objects.create(slug="tablet", name="Tablet")
    elif mismatch == "conflict_evidence":
        variant.attributes["identity_conflicts"] = ["package"]
    elif mismatch == "replica":
        variant.title += " replica"
    elif mismatch == "page_replica":
        variant.page.title = "Counterfeit replica"
        variant.page.save(update_fields=["title"])
    else:
        variant.attributes = ["invalid"]
    variant.save()
    assert quotes(observed_market) == []
    # The raw source observation still exists; it is not shown as this product.
    assert public_observed_offers(now=observed_market["now"]).count() == 1


@pytest.mark.parametrize("mismatch", ["external_id", "page", "revision"])
def test_price_requires_exact_source_item_and_an_earlier_assignment(observed_market, mismatch):
    variant, _ = replacement(observed_market)
    if mismatch == "external_id":
        variant.external_id = "other-sku"
        variant.save(update_fields=["external_id"])
    elif mismatch == "page":
        variant.page = RetailerProductPage.objects.create(
            source=observed_market["source"],
            external_id="another-page",
            url="https://shop.example/q",
        )
        variant.save(update_fields=["page"])
    else:
        RetailerVariant.objects.filter(pk=observed_market["variant"].pk).update(revision=3)
    assert quotes(observed_market) == []


def test_latest_prior_assignment_wins_without_falling_back_to_an_older_requested_product(
    observed_market,
):
    variant, _ = replacement(observed_market, revision=3)
    first = observed_market["product"]
    latest = CatalogProduct.objects.create(
        category=first.category,
        title=first.title,
        brand=first.brand,
        model=first.model,
        attributes=first.attributes,
        identity_key="latest-assignment",
    )
    RetailerVariant.objects.create(
        page=variant.page,
        external_id=variant.external_id,
        revision=2,
        is_current=False,
        category=latest.category,
        title=latest.title,
        brand=latest.brand,
        model=latest.model,
        attributes=latest.attributes,
        identity_hash="latest-linked",
        product=latest,
        status="matched",
    )
    assert quotes(observed_market) == []
    both = observed_price_quotes([first, latest], now=observed_market["now"])
    assert both[first.pk] == []
    assert len(both[latest.pk]) == 1
    assert both[latest.pk][0].observed_product_id == latest.pk


@pytest.mark.parametrize(
    "blocked",
    ["source", "source_store", "seller", "product", "demo_source", "demo_seller", "demo_product"],
)
def test_inactive_and_demo_records_are_not_exposed(observed_market, blocked):
    source, store = observed_market["source"], observed_market["store"]
    if blocked in {"seller", "demo_seller"}:
        seller = Store.objects.create(name="Independent seller", slug="independent")
        Offer.objects.filter(pk=observed_market["offer"].pk).update(seller=seller)
        Store.objects.filter(pk=seller.pk).update(
            **({"is_active": False} if blocked == "seller" else {"is_demo": True})
        )
    elif blocked == "source":
        Source.objects.filter(pk=source.pk).update(enabled=False)
    elif blocked in {"source_store", "demo_source"}:
        Store.objects.filter(pk=store.pk).update(
            **({"is_active": False} if blocked == "source_store" else {"is_demo": True})
        )
    else:
        observed_market["product"].is_active = blocked != "product"
        observed_market["product"].is_demo = blocked == "demo_product"
        observed_market["product"].save()
    assert quotes(observed_market) == []


def test_explicit_demo_mode_and_replica_boundary_are_preserved(observed_market, settings):
    product, store = observed_market["product"], observed_market["store"]
    product.is_demo = store.is_demo = True
    product.save()
    store.save()
    settings.CATALOG_DEMO_ENABLED = True
    assert quotes(observed_market)[0].pk == observed_market["offer"].pk
    variant = observed_market["variant"]
    variant.title += " replica"
    variant.save(update_fields=["title"])
    assert quotes(observed_market) == []
    assert not public_observed_offers(now=observed_market["now"]).exists()


def test_explicit_filters_are_preserved_without_default_registration_gate(observed_market):
    _, offer = replacement(observed_market)
    assert quotes(observed_market)[0].pk == offer.pk
    assert quotes(observed_market, registration="any")[0].pk == offer.pk
    assert quotes(observed_market, registration="registered") == []
    assert (
        quotes(observed_market, registration="unknown", color="BLACK", condition="new")[0].pk
        == offer.pk
    )
    assert quotes(observed_market, color="white") == []
    assert quotes(observed_market, condition="used") == []


def test_summary_prefers_fresh_cash_stock_before_lower_recorded_prices(observed_market):
    first = observed_market["offer"]
    Offer.objects.filter(pk=first.pk).update(
        price_toman=1, last_seen_at=observed_market["now"] - timedelta(days=3)
    )
    second_store = Store.objects.create(name="Fresh installment seller", slug="installment")
    installment = Offer.objects.create(
        variant=first.variant,
        seller=second_store,
        price_toman=2,
        price_kind="installment",
        last_seen_at=observed_market["now"],
    )
    cash_store = Store.objects.create(name="Fresh cash seller", slug="cash")
    cash = Offer.objects.create(
        variant=first.variant, seller=cash_store, price_toman=3, last_seen_at=observed_market["now"]
    )
    summary = observed_price_summary(quotes(observed_market))
    assert summary["min_price"] == 1 and summary["max_price"] == 3
    assert summary["min_offer"].pk == first.pk
    assert summary["preferred_offer"].pk == cash.pk
    assert summary["offer_count"] == summary["store_count"] == summary["site_count"] == 3
    Offer.objects.filter(pk=cash.pk).update(availability="out_of_stock")
    assert observed_price_summary(quotes(observed_market))["preferred_offer"].pk == installment.pk


def test_empty_summary_has_no_manufactured_amount():
    summary = observed_price_summary([])
    assert summary["min_price"] is None and summary["max_price"] is None
    assert summary["preferred_offer"] is None and summary["min_offer"] is None
    assert summary["offer_id"] is None and summary["offer_count"] == 0


def test_batch_lookup_has_constant_query_count_and_does_not_modify_any_rows(
    observed_market, django_assert_num_queries
):
    replacement(observed_market)
    other = CatalogProduct.objects.create(
        category=observed_market["product"].category,
        title="Unrelated",
        brand="other",
        model="unrelated",
        identity_key="unrelated-observed-product",
    )
    before = list(RetailerVariant.objects.values("id", "product_id", "status", "attributes"))
    # Linked and provisional observations use separate index-friendly queries.
    with django_assert_num_queries(3):
        result = observed_price_quotes(
            [observed_market["product"], other], now=observed_market["now"]
        )
        assert len(result[observed_market["product"].pk]) == 1
        assert result[other.pk] == []
        for quote in result[observed_market["product"].pk]:
            assert quote.variant.page.source.store.name and quote.seller.name
    assert list(RetailerVariant.objects.values("id", "product_id", "status", "attributes")) == before
