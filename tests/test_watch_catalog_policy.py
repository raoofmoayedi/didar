from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from catalog.models import BaseProduct, Category, Offer, ProductPage, Source, SourceVariant, Store
from catalog.services.observed_pricing import public_observed_offers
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
    page = ProductPage.objects.create(
        source=source, external_id=key, url=f"https://watch.example/{key}"
    )
    variant = SourceVariant.objects.create(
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


def test_home_watch_count_matches_public_catalog_and_hides_low_prices(client, watch_market):
    category, _, _ = watch_market
    low = add_offer(watch_market, "cheap", 9_999_999)
    boundary = add_offer(watch_market, "boundary", 10_000_000)
    high = add_offer(watch_market, "high", 15_000_000)
    missing = add_offer(watch_market, "unpriced", None)
    add_offer(watch_market, "retired", 20_000_000, current=False)
    product = BaseProduct.objects.create(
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
    assert exact_identity_for(old).eligible and not _source_proof(old)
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
