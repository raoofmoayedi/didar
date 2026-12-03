from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    CatalogProduct,
    Category,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from catalog.services.observed_pricing import observed_price_quotes, public_observed_offers
from catalog.services.visibility import (
    _prepared_visibility,
    live_products,
    public_catalog_products,
    public_visibility_scope,
    scoped_compatible_variants,
)
from ingestion.digital_evidence import digital_property_claims
from ingestion.identity_evidence import PUBLIC_IDENTITY_SCOPE
from ingestion.services import ingest_record
from matching.evidence import evidence_snapshot_for_variant
from matching.exact_catalog import _source_proof, exact_identity_for
from matching.tasks import match_pending_variants

pytestmark = pytest.mark.django_db


@pytest.fixture
def watch_market(settings):
    settings.CATALOG_WATCH_MIN_PRICE_TOMAN = 10_000_000
    settings.CATALOG_PUBLIC_CACHE_SECONDS = 0
    settings.CATALOG_DEMO_ENABLED = False
    category = Category.objects.create(slug="watch", name="Watch")
    store = Store.objects.create(name="Watch Shop", slug="watch-shop")
    source = Source.objects.create(
        store=store, adapter="farnaa", key="watch-shop", base_url="https://watch.example"
    )
    return category, store, source


def add_offer(market, key, price, *, product=None, current=True):
    category, store, source = market
    page = RetailerProductPage.objects.create(
        source=source, external_id=key, url=f"https://watch.example/{key}"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        category=category,
        external_id=key,
        title=f"Watch {key}",
        brand="test",
        model=key,
        identity_hash=key,
        product=product,
        is_current=current,
    )
    return Offer.objects.create(variant=variant, seller=store, price_toman=price)


def test_request_visibility_matches_original_policy_and_refreshes_for_each_visitor(
    watch_market, settings, django_assert_num_queries
):
    settings.CATALOG_HIDE_UNPRICED = True
    category, _, _ = watch_market
    products = {}
    for key, price in (("valid", 15_000_000), ("cheap", 9_000_000), ("missing", None)):
        product = CatalogProduct.objects.create(
            category=category, title=f"Watch {key}", brand="test", model=key, identity_key=key
        )
        products[key] = product
        add_offer(watch_market, key, price, product=product)
    # A conflicting copy claim must not lower an original product's
    # eligible price, even when it shares a CatalogProduct in legacy data.
    replica = add_offer(watch_market, "replica", 8_000_000, product=products["valid"])
    replica.variant.title = "Watch replica"
    replica.variant.save(update_fields=["title"])
    expected = set(
        CatalogProduct.objects.filter(public_catalog_products()).values_list("pk", flat=True)
    )
    expected_offers = set(public_observed_offers().values_list("pk", flat=True))
    expected_quotes = {
        pk: [offer.pk for offer in offers]
        for pk, offers in observed_price_quotes(products.values()).items()
    }
    assert expected == {products["valid"].pk}
    with public_visibility_scope():
        assert (
            set(CatalogProduct.objects.filter(public_catalog_products()).values_list("pk", flat=True))
            == expected
        )
        assert set(public_observed_offers().values_list("pk", flat=True)) == expected_offers
        assert {
            pk: [offer.pk for offer in offers]
            for pk, offers in observed_price_quotes(products.values()).items()
        } == expected_quotes
        # Once per request, not a second planning-heavy nested query for
        # every component of the page.
        with django_assert_num_queries(0):
            live_products()
            public_catalog_products()
    add_offer(watch_market, "new-cheap", 8_000_000, product=products["valid"])
    with public_visibility_scope():
        assert not CatalogProduct.objects.filter(public_catalog_products()).exists()


def test_prepared_membership_reuses_public_checks_but_admin_reads_fresh(
    watch_market, settings, django_assert_num_queries
):
    settings.CATALOG_PUBLIC_CACHE_SECONDS = 30
    settings.CATALOG_HIDE_UNPRICED = True
    category, _, _ = watch_market
    product = CatalogProduct.objects.create(
        category=category, title="Watch valid", brand="test", model="valid", identity_key="valid"
    )
    offer = add_offer(watch_market, "valid", 15_000_000, product=product)
    replica = add_offer(watch_market, "copy", 8_000_000, product=product)
    replica.variant.title = "Watch replica"
    replica.variant.save(update_fields=["title"])
    _prepared_visibility.clear()
    try:
        with public_visibility_scope():
            expected = scoped_compatible_variants([product.pk], visible_categories=True)
        with public_visibility_scope(prepare=True):
            assert CatalogProduct.objects.filter(public_catalog_products()).exists()
            assert scoped_compatible_variants([product.pk], visible_categories=True) == expected
        with public_visibility_scope(use_prepared=True), django_assert_num_queries(0):
            public_catalog_products()
            assert scoped_compatible_variants([product.pk], visible_categories=True) == (
                (offer.variant_id, product.pk),
            )
        add_offer(watch_market, "new-cheap", 8_000_000, product=product)
        with public_visibility_scope():
            assert not CatalogProduct.objects.filter(public_catalog_products()).exists()
        with public_visibility_scope(prepare=True):
            assert not CatalogProduct.objects.filter(public_catalog_products()).exists()
        with public_visibility_scope(use_prepared=True):
            assert not CatalogProduct.objects.filter(public_catalog_products()).exists()
    finally:
        _prepared_visibility.clear()


def test_home_watch_count_matches_public_catalog_and_hides_low_prices(client, watch_market):
    category, _, _ = watch_market
    low = add_offer(watch_market, "cheap", 9_999_999)
    boundary = add_offer(watch_market, "boundary", 10_000_000)
    high = add_offer(watch_market, "high", 15_000_000)
    missing = add_offer(watch_market, "unpriced", None)
    add_offer(watch_market, "retired", 20_000_000, current=False)
    product = CatalogProduct.objects.create(
        category=category,
        title="Linked watch",
        model="linked",
        brand="test",
        identity_key="linked-watch",
    )
    linked = add_offer(watch_market, "linked", 20_000_000, product=product)
    home = client.get(reverse("home"))
    tile = next(c for c in home.context["categories"] if c.slug == "watch")
    assert tile.product_count == 1 and tile.display_count == 3
    result = client.get(reverse("category", args=["watch"]))
    assert result.context["display_total_result_count"] == 3
    assert {o.pk for o in result.context["source_display_page"]} == {boundary.pk, high.pk}
    assert {o.pk for o in public_observed_offers(include_unpriced=True)} == {
        boundary.pk,
        high.pk,
        linked.pk,
    }
    assert client.get(reverse("offer", args=[low.pk])).status_code == 404
    assert client.get(reverse("offer", args=[missing.pk])).status_code == 404
    assert client.get(reverse("offer", args=[boundary.pk])).status_code == 200
    # A cheap offer on a merged product hides the whole product rather than
    # advertising an artificially higher minimum.
    add_offer(watch_market, "linked-cheap", 9_000_000, product=product)
    assert client.get(reverse("product", args=[product.pk])).status_code == 404
    assert client.get(reverse("api_product", args=[product.pk])).status_code == 404
    assert client.get(reverse("offer", args=[linked.pk])).status_code == 404
    assert (
        client.get(reverse("category", args=["watch"])).context["display_total_result_count"] == 2
    )
    assert Offer.objects.filter(pk=low.pk).exists()


def test_hidden_network_and_console_minimum_cover_public_routes(client, watch_market, settings):
    settings.CATALOG_NETWORK_ENABLED = False
    settings.CATALOG_CONSOLE_MIN_PRICE_TOMAN = 20_000_000
    _, store, source = watch_market
    console = Category.objects.create(slug="console", name="Console")
    network = Category.objects.create(slug="network", name="Router")
    console_market = console, store, source
    low = add_offer(console_market, "cheap-console", 19_999_999)
    equal = add_offer(console_market, "boundary-console", 20_000_000)
    missing = add_offer(console_market, "unpriced-console", None)
    product = CatalogProduct.objects.create(
        category=console, title="Linked console", identity_key="linked-console"
    )
    linked = add_offer(console_market, "linked-console", 25_000_000, product=product)
    router = CatalogProduct.objects.create(
        category=network, title="Router", identity_key="hidden-router"
    )
    router_offer = add_offer((network, store, source), "router", 30_000_000, product=router)
    home = client.get(reverse("home"))
    assert "network" not in {c.slug for c in home.context["categories"]}
    assert client.get(reverse("category", args=["network"])).status_code == 404
    assert client.get(reverse("product", args=[router.pk])).status_code == 404
    for offer in (low, missing, router_offer):
        assert client.get(reverse("offer", args=[offer.pk])).status_code == 404
    assert client.get(reverse("offer", args=[equal.pk])).status_code == 200
    assert {o.pk for o in public_observed_offers()} == {equal.pk, linked.pk}
    assert (
        client.get(reverse("category", args=["console"])).context["display_total_result_count"] == 2
    )
    add_offer(console_market, "linked-console-cheap", 19_000_000, product=product)
    assert client.get(reverse("product", args=[product.pk])).status_code == 404
    assert client.get(reverse("offer", args=[linked.pk])).status_code == 404
    assert client.get(reverse("api_product", args=[product.pk])).status_code == 404
    assert {o.pk for o in public_observed_offers()} == {equal.pk}
    assert list(client.get(reverse("store", args=[store.slug])).context["page_obj"]) == [equal]
    assert Offer.objects.filter(pk__in=[low.pk, router_offer.pk]).count() == 2


def test_watch_replay_restores_actual_case_evidence_and_automatically_matches(watch_market):
    category, store, source = watch_market
    model = "watch series 11 44mm gps"
    title = "اپل واچ سری 11 سایز 44 میلی متر GPS"
    raw = {
        "external_id": "example-watch",
        "url": "https://watch.example/11",
        "title": title,
        "brand": "apple",
        "model": model,
        "category": "watch",
        "attributes": {"case_mm": 44, "case_material": "aluminum", "connectivity": "gps"},
        "_identity_source_scope": PUBLIC_IDENTITY_SCOPE,
        "_retailer_evidence": {
            "model": "Apple Watch Series 11 44mm GPS",
            "properties": [{"label": "جنس بدنه", "value": "آلومینیوم"}],
        },
        "variants": [
            {
                "external_id": "sku",
                "price": 20_000_000,
                "currency": "IRT",
                "availability": "in_stock",
                "_selected_entity": {
                    "brand": "apple",
                    "model": model,
                    "source": "retailer.product",
                },
                "_selected_identity": [
                    {
                        "field": "case_material",
                        "value": "aluminum",
                        "raw": "آلومینیوم",
                        "source": "properties",
                    },
                    {"field": "connectivity", "value": "gps", "raw": "GPS", "source": "title"},
                ],
            }
        ],
    }
    when = timezone.now() - timedelta(days=2)
    with patch("ingestion.services.materialize_watch_identity"):
        old = ingest_record(source, raw, observed_at=when)[0]
    # The saved selected title now supplies the missing case-size proof
    # without changing historical evidence. Replaying still materializes it.
    assert exact_identity_for(old).eligible and _source_proof(old)
    snapshot = old.offers.get().observations.get().snapshot
    new = ingest_record(
        source, snapshot.raw_data, observed_at=when, replay_snapshot_id=snapshot.pk
    )[0]
    assert old.pk != new.pk and old.identity_hash == new.identity_hash
    assert new.offers.get().price_toman == 20_000_000
    assert new.offers.get().last_seen_at == when
    assert evidence_snapshot_for_variant(new)["status"] == "linked"
    assert _source_proof(new)
    match_pending_variants(variant_ids=[new.pk], limit=1)
    new.refresh_from_db()
    assert new.product_id
    old.refresh_from_db()
    assert not old.is_current
    assert old.offers.get().observations.get().price_toman == 20_000_000


def test_connectivity_reports_lte_and_explicit_absence_not_bluetooth_capability():
    def facts(label, value):
        return {
            c["field"]: c["value"]
            for c in digital_property_claims("watch", {label: value}, "specs")
        }

    assert facts("اتصالات", "Bluetooth, Wi-Fi, 4G LTE")["connectivity"] == "cellular"
    assert facts("شبکه های مخابراتی قابل پشتیبانی", "ندارد")["connectivity"] == "non_cellular"
    assert facts("اتصالات", "Bluetooth, Wi-Fi") == {}
    assert facts("اتصالات", "Wi-Fi") == {}
    assert facts("اتصالات", "بدون LTE") == {}
    assert facts("ساختار بدنه", "بدنه آلومینیومی و بند سیلیکونی")["case_material"] == "aluminum"
    assert facts("ساختار بدنه", "بدنه تیتانیومی، بدنه آلومینیومی") == {}
