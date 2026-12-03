from copy import deepcopy
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from catalog.demo import CATALOG, demo_record
from catalog.models import (
    BaseProduct,
    Category,
    Offer,
    PriceObservation,
    ReviewTask,
    Source,
    SourceVariant,
    Store,
)
from catalog.profiles import (
    PROFILES,
    identity_conflicts,
    identity_key,
    missing_identity,
    normalize_attributes,
    normalize_text,
)
from catalog.services.pricing import eligible_offers, price_anomalies, price_history, price_summary
from catalog.services.search import parse_query, search_products
from ingestion.services import ingest_record
from matching.services import create_product_from_variant


@pytest.fixture(autouse=True)
def explicit_demo_catalog(settings):
    # Pricing fixtures below use the explicit synthetic catalog.
    settings.CATALOG_DEMO_ENABLED = True


@pytest.mark.parametrize("item", CATALOG)
def test_every_demo_identity_is_complete(item):
    category, brand, model, _, _, attrs = item
    assert not missing_identity(category, brand, model, attrs)


@pytest.mark.parametrize("index", range(0, 20, 2))
def test_variants_in_every_category_have_distinct_identity(index):
    category, brand, model, _, _, first = CATALOG[index]
    second = CATALOG[index + 1][-1]
    assert identity_conflicts(category, first, second)
    assert identity_key(category, brand, model, first) != identity_key(
        category, brand, model, second
    )


def test_persian_and_units_normalize_without_inventing_unknown_values():
    assert normalize_text("  گوشي ۱۲۸ گيگ  ") == "گوشی 128 گیگ"
    assert normalize_attributes("phone", {"storage": "۱ TB", "ram": "نامشخص"}) == {
        "storage_gb": 1024
    }
    assert "storage_gb" in missing_identity("phone", "NOVA", "N1", {"package": "standard"})
    assert "lens" in missing_identity("camera", "PHOTON", "Mark4", {"package": "kit"})
    assert "package" in missing_identity("camera", "PHOTON", "Mark4", {})


@pytest.fixture
def phone(db):
    Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(slug="aria", name="نمونه", is_demo=True)
    source = Source.objects.create(
        store=store, key="aria", base_url="https://aria.example", adapter="inline"
    )
    variant = ingest_record(source, demo_record(0, "aria"))[0]
    product = create_product_from_variant(variant)
    return source, product, variant.offers.get()


def test_vendor_count_deduplicates_colors_but_distinguishes_marketplace_merchants(phone):
    from catalog.models import SourceVariant
    from catalog.services.pricing import catalog_sellers, price_summaries

    source, product, first = phone
    first.merchant_name = "Vendor A"
    first.save()
    original = first.variant
    for index, name in enumerate(["Vendor A", "Vendor B"]):
        variant = SourceVariant.objects.create(
            page=original.page,
            external_id=f"merchant-{index}",
            category=product.category,
            title=product.title,
            brand=product.brand,
            model=product.model,
            attributes=product.attributes,
            identity_hash=product.identity_key,
            product=product,
        )
        Offer.objects.create(
            variant=variant,
            seller=source.store,
            merchant_name=name,
            price_toman=first.price_toman,
            registration="registered",
        )
    summary = price_summary(product)
    bulk = price_summaries([product])[product.pk]
    assert summary["store_count"] == bulk["store_count"] == 2
    assert summary["site_count"] == bulk["site_count"] == 1
    assert summary["offer_count"] == 3
    assert len(catalog_sellers([product])[product.pk]) == 2


@pytest.mark.parametrize("registration", [None, "any", "unknown", "registered", "unregistered"])
def test_bulk_price_summary_preserves_filters_with_one_query(
    phone, django_assert_num_queries, registration
):
    from catalog.services.pricing import price_summaries

    _, product, offer = phone
    offer.registration = "unknown"
    offer.save(update_fields=["registration"])
    expected = price_summary(product, registration=registration)
    with django_assert_num_queries(1):
        result = price_summaries([product], registration=registration)
    actual = result.get(
        product.pk, {"min_price": None, "max_price": None, "store_count": 0, "offer_count": 0}
    )
    assert actual == {key: expected[key] for key in actual}


@pytest.mark.parametrize(
    "changes",
    [
        {"availability": "out_of_stock"},
        {"availability": "unknown"},
        {"price_kind": "installment"},
        {"price_toman": None},
        {"price_toman": 0},
        {"condition": "used"},
        {"registration": "unknown"},
        {"registration": "unregistered"},
        {"registration": "not_applicable"},
        {"last_seen_at": timezone.now() - timedelta(days=3)},
    ],
)
def test_ineligible_offers_cannot_win_default_comparison(phone, changes):
    _, product, offer = phone
    assert price_summary(product)["min_price"] == 24_800_000
    Offer.objects.filter(pk=offer.pk).update(**changes)
    assert price_summary(product)["min_price"] is None


def test_inactive_seller_and_retired_identity_excluded(phone):
    _, product, offer = phone
    offer.seller.is_active = False
    offer.seller.save()
    assert not eligible_offers(product).exists()
    offer.seller.is_active = True
    offer.seller.save()
    offer.variant.is_current = False
    offer.variant.save(update_fields=["is_current"])
    assert not eligible_offers(product).exists()


def test_explicit_condition_filter_and_empty_registration(phone):
    _, product, offer = phone
    assert eligible_offers(product, registration="").count() == 1
    offer.condition = "used"
    offer.registration = "unregistered"
    offer.save()
    assert eligible_offers(product, condition="used", registration="unregistered").count() == 1
    assert not eligible_offers(product).exists()


def test_unspecified_condition_defaults_to_new_without_changing_evidence(phone):
    _, product, offer = phone
    Offer.objects.filter(pk=offer.pk).update(condition="unknown")
    offer.refresh_from_db()
    assert offer.condition == "unknown"
    assert offer.public_condition == "new"
    assert price_summary(product)["min_price"] == offer.price_toman
    assert not eligible_offers(product, condition="used").exists()


def test_history_uses_observed_conditions_and_identity_revision(phone):
    source, product, offer = phone
    record = demo_record(0, "aria")
    record["variants"][0]["price"] = 1000
    record["variants"][0]["condition"] = "used"
    ingest_record(source, record)
    assert price_history(product)[0]["price"] == 24_800_000
    assert price_summary(product)["min_price"] is None
    record["attributes"]["storage_gb"] = 256
    record["variants"][0]["condition"] = "new"
    record["variants"][0]["price"] = 28_400_000
    new_variant = ingest_record(source, record)[0]
    new_product = create_product_from_variant(new_variant)
    assert new_product.pk != product.pk
    assert price_summary(new_product)["min_price"] == 28_400_000
    assert price_history(product)[0]["price"] == 24_800_000
    assert price_history(new_product)[0]["price"] == 28_400_000
    offer.refresh_from_db()
    assert offer.availability == "discontinued"


def test_price_history_does_not_infer_missing_conditions(phone):
    _, product, offer = phone
    PriceObservation.objects.create(
        offer=offer,
        price_toman=1,
        availability="in_stock",
        event_key="missing-conditions",
        conditions={},
    )
    assert price_history(product)[0]["price"] == 24_800_000


def test_anomaly_requires_three_sellers_with_equal_offer_conditions(phone):
    _, product, _ = phone
    for store_index, slug in enumerate(("madar", "avan"), start=1):
        store = Store.objects.create(slug=slug, name=slug, is_demo=True)
        source = Source.objects.create(store=store, key=slug, base_url=f"https://{slug}.example")
        variant = ingest_record(source, demo_record(0, slug, store_index))[0]
        create_product_from_variant(variant)
    assert any(a["kind"] == "cross_store" for a in price_anomalies(product))
    Offer.objects.filter(seller__slug="avan").update(warranty="ضمانت متفاوت")
    assert not any(a["kind"] == "cross_store" for a in price_anomalies(product))


def test_natural_language_search_and_capacity_filter(phone):
    source, product, _ = phone
    second = demo_record(1, "aria")
    create_product_from_variant(ingest_record(source, second)[0])
    assert parse_query("گوشی زیر ۳۰ میلیون تومان با ۸ گیگ رم") == {
        "category": "phone",
        "max_price": 30_000_000,
        "ram_gb": 8,
    }
    assert len(search_products("گوشی زیر ۳۰ میلیون تومان با ۸ گیگ رم")) == 2
    assert search_products("گوشی تا ۲۵ میلیون")[0].pk == product.pk
    assert len(search_products("NOVA", storage_gb=256)) == 1
    assert search_products("nothinglikeacatalogentry", mode="lexical") == []
    assert search_products("NOVA", mode="vector")
    prices = [p.min_price for p in search_products(sort="price_desc")]
    assert prices == sorted(prices, reverse=True)


@pytest.mark.parametrize("query", ["گوشی تا ۱.۲.۳ میلیون", "گوشی زیر ... تومان"])
def test_malformed_free_text_budget_does_not_crash_search(phone, query):
    assert "max_price" not in parse_query(query)
    assert search_products(query)


@pytest.mark.django_db
def test_complete_seed_is_repeatable_and_web_api_has_configured_categories(settings, tmp_path, client):
    settings.DATA_DIR = tmp_path
    settings.DEBUG = True
    settings.CATALOG_WATCH_MIN_PRICE_TOMAN = 0  # Synthetic demo prices, not merchandising policy.
    settings.CATALOG_CONSOLE_MIN_PRICE_TOMAN = 0
    settings.CATALOG_NETWORK_ENABLED = True
    settings.CATALOG_CAMERA_ENABLED = True
    output = StringIO()
    call_command("seed_demo", demo_user=True, stdout=output)
    assert Category.objects.count() == len(PROFILES) == 11
    assert BaseProduct.objects.count() == 20
    assert Offer.objects.count() == 63
    assert PriceObservation.objects.count() == 423
    assert ReviewTask.objects.filter(status="pending").count() == 3
    assert (tmp_path / "demo-credentials.txt").exists()
    before = deepcopy(list(BaseProduct.objects.values_list("pk", "identity_key")))
    call_command("seed_demo", stdout=StringIO())
    assert list(BaseProduct.objects.values_list("pk", "identity_key")) == before
    assert PriceObservation.objects.count() == 423
    assert Offer.objects.count() == 63
    assert ReviewTask.objects.filter(status="pending").count() == 3
    for slug in PROFILES:
        response = client.get("/api/search/", {"category": slug})
        assert response.status_code == 200
        assert response.json()["count"] == (0 if slug == "clothing" else 2)
        assert all(row["is_demo"] and row["store_count"] == 3 for row in response.json()["results"])
    product = BaseProduct.objects.first()
    assert client.get(f"/product/{product.pk}/").status_code == 200
    assert len(price_history(product)) == 7


@pytest.mark.parametrize(
    ("category", "key", "value", "expected"),
    [
        ("television", "screen_inches", "۵۵ inches", 55),
        ("watch", "case_mm", "۴٫۵ cm", 45),
        ("monitor", "refresh_hz", "0.144 kHz", 144),
        ("phone", "ram_gb", "8192 MB", 8),
        ("phone", "storage_gb", "9007199254740993", 9007199254740993),
    ],
)
def test_numeric_identity_units_are_dimension_specific_and_precise(category, key, value, expected):
    assert normalize_attributes(category, {key: value})[key] == expected


@pytest.mark.parametrize(
    ("category", "attrs"),
    [
        ("phone", {"storage_gb": "128 Hz"}),
        ("television", {"screen_inches": "55 GB"}),
        ("network", {"pack_count": 1.5}),
        ("phone", {"ram_gb": "1,23 GB"}),
        ("phone", {"storage": 128, "storage_gb": 256}),
        ("phone", {"storage_gb": "1.0000000000000000000000000000000000001"}),
    ],
)
def test_invalid_units_and_conflicting_aliases_cannot_create_identity(category, attrs):
    with pytest.raises(ValueError):
        normalize_attributes(category, attrs)


def test_equivalent_connectivity_and_explicit_booleans_share_identity():
    assert normalize_attributes("tablet", {"connectivity": "Wi-Fi"}) == {"connectivity": "wifi"}
    assert normalize_attributes("audio", {"anc": "بله"}) == {"anc": True}
    assert normalize_attributes("audio", {"anc": "false"}) == {"anc": False}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("گوشی زیر ۳۰٬۰۰۰٬۰۰۰ تومان", 30_000_000),
        ("هدفون تا ۱٫۵ میلیون", 1_500_000),
        ("گوشی حداکثر 30 000 000 تومان", 30_000_000),
    ],
)
def test_budget_parser_handles_persian_decimal_and_grouping(text, expected):
    assert parse_query(text)["max_price"] == expected


def test_search_normalizes_filters_and_reversed_ram_phrase(phone):
    _, product, _ = phone
    assert parse_query("گوشی با رم ۸ گیگ")["ram_gb"] == 8
    assert [p.pk for p in search_products("NOVA", storage_gb="۱۲۸ GB")] == [product.pk]
    assert search_products("NOVA", storage_gb="128 Hz") == []
    assert search_products("NOVA", storage_gb="نامشخص") == []
    assert search_products("گوشی با رم ۸ گیگ")


def test_persian_brand_alias_is_consistent_in_query_and_brand_filter(phone):
    source, _, _ = phone
    record = demo_record(0, "aria")
    record.update(external_id="samsung", url="https://aria.example/samsung", brand="سامسونگ")
    product = create_product_from_variant(ingest_record(source, record)[0])
    assert [p.pk for p in search_products("سامسونگ", mode="lexical")] == [product.pk]
    assert [p.pk for p in search_products(brand="سامسونگ")] == [product.pk]


def test_price_filters_apply_to_historical_conditions_and_future_quotes_are_excluded(phone):
    source, product, offer = phone
    record = demo_record(0, "aria")
    record["variants"][0].update(
        condition="used", color="سفید", registration="unregistered", price=5000
    )
    ingest_record(source, record, observed_at=timezone.now() - timedelta(days=1))
    assert [
        point["price"]
        for point in price_history(
            product,
            color="سفید",
            condition="used",
            registration="unregistered",
        )
    ] == [5000]
    assert [point["price"] for point in price_history(product)] == [24_800_000]
    assert not price_history(product, color="سفید")
    assert not price_anomalies(product, color="سفید")
    Offer.objects.filter(pk=offer.pk).update(last_seen_at=timezone.now() + timedelta(days=2))
    assert not eligible_offers(product).exists()


def test_disabled_source_and_out_of_stock_observation_do_not_distort_prices(phone):
    source, product, _ = phone
    record = demo_record(0, "aria")
    record["variants"][0].update(price=100, availability="out_of_stock")
    ingest_record(source, record, observed_at=timezone.now() - timedelta(hours=1))
    assert price_anomalies(product) == []
    source.enabled = False
    source.save(update_fields=["enabled"])
    assert price_summary(product)["min_price"] is None
    assert price_history(product)  # Historical evidence survives a disabled source.


def test_anomaly_cannot_use_a_different_historical_offer_cohort(phone):
    source, product, offer = phone
    record = demo_record(0, "aria")
    record["variants"][0]["price"] = 50_000_000
    ingest_record(source, record)
    assert any(item["kind"] == "change" for item in price_anomalies(product))
    Offer.objects.filter(pk=offer.pk).update(color="سفید")
    assert price_anomalies(product, color="سفید") == []


@pytest.mark.django_db
def test_next_day_reseed_preserves_historical_events_and_corrected_review(settings, tmp_path):
    settings.DATA_DIR = tmp_path
    settings.CATALOG_NETWORK_ENABLED = True
    settings.CATALOG_CAMERA_ENABLED = True
    first_time = timezone.now() - timedelta(days=1)
    with patch("django.utils.timezone.now", return_value=first_time):
        call_command("seed_demo", stdout=StringIO())
    original = list(
        PriceObservation.objects.values_list("pk", "observed_at", "price_toman", "conditions")
    )
    source = Source.objects.get(key="demo-aria")
    correction = demo_record(0, "aria")
    correction["external_id"] = "review-missing-storage"
    correction["url"] = "https://aria.example/review/missing-storage"
    corrected = ingest_record(source, correction)[0]
    corrected_id = corrected.pk
    call_command("seed_demo", stdout=StringIO())
    assert (
        list(
            PriceObservation.objects.filter(pk__in=[row[0] for row in original]).values_list(
                "pk",
                "observed_at",
                "price_toman",
                "conditions",
            )
        )
        == original
    )
    # Only a new day of normal offers is appended; no overlapping-day correction rows.
    assert PriceObservation.objects.count() == 423 + 1 + 60
    corrected.refresh_from_db()
    assert corrected.is_current and corrected.pk == corrected_id
    assert corrected.attributes["storage_gb"] == 128


@pytest.mark.django_db
def test_seed_respects_disabled_categories(settings):
    settings.CATALOG_CAMERA_ENABLED = False
    settings.CATALOG_NETWORK_ENABLED = False
    call_command("seed_demo", stdout=StringIO())
    assert BaseProduct.objects.filter(category__slug="phone").exists()
    assert not SourceVariant.objects.filter(category__slug__in=["camera", "network"]).exists()
