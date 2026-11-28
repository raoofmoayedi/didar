import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from catalog.macbook import macbook_title_facts
from catalog.models import BaseProduct, Category, Source, Store
from ingestion.crawlers import JSONLDCrawler
from ingestion.money import RecordError
from ingestion.services import ingest_record
from matching.services import match_variant

pytestmark = pytest.mark.django_db


def retailer_record(slug, title, *, merchant_code=None, selected_group=False):
    Category.objects.get_or_create(slug="laptop", defaults={"name": "Laptop"})
    origin = f"https://{slug}.example"
    store = Store.objects.create(name=slug, slug=slug, website=origin)
    source = Source.objects.create(store=store, key=slug, base_url=origin, adapter="jsonld")
    node = {
        "@type": "Product",
        "name": title,
        "sku": merchant_code or "one",
        "offers": {
            "@type": "Offer",
            "price": 85000,
            "priceCurrency": "IRT",
            "availability": "https://schema.org/InStock",
        },
    }
    if merchant_code:
        node["mpn"] = merchant_code
    brand = {"@type": "Brand", "name": "Apple"}
    if selected_group:
        node = {"@type": "ProductGroup", "name": title, "brand": brand, "hasVariant": [node]}
    else:
        node["brand"] = brand
    html = f'<script type="application/ld+json">{json.dumps(node)}</script>'
    (record,) = JSONLDCrawler(source).parse_html(html, origin + "/product", {"category": "laptop"})
    return source, record


def test_selected_macbook_titles_compare_across_three_merchants():
    samples = [
        ("one", "MacBook Pro M5 رم 24GB SSD 1TB MDE34", None, True),
        ("two", "MacBook Pro MDE34 M5 24GB RAM-1TB SSD", "RT45220", False),
        ("three", "مک بوک پرو Apple M5 10-10Core/1TB/24GB مدل MDE34", None, False),
        ("other-ram", "MacBook Pro M5 MDE34 32GB 1TB SSD", None, False),
        ("other-part", "MacBook Pro M5 MDE64 24GB 1TB SSD", None, False),
        ("other-region", "MacBook Pro M5 MDE34LL/A 24GB 1TB SSD", None, False),
    ]
    rows = []
    for slug, title, sku, group in samples:
        source, record = retailer_record(slug, title, merchant_code=sku, selected_group=group)
        rows.append(ingest_record(source, record)[0])
    for row in rows:
        match_variant(row)
        row.refresh_from_db()
    assert BaseProduct.objects.count() == 1
    assert {r.product_id for r in rows[:3]} == {BaseProduct.objects.get().pk}
    assert all(r.product_id is None for r in rows[3:])
    assert rows[1].model == "mde34"
    assert rows[2].attributes["storage_gb"] == 1024


@pytest.mark.parametrize("suffix", [" CTO", " bundle", " استوک", " 512GB SSD", " یا MDE64"])
def test_ambiguous_or_modified_macbook_titles_cannot_supply_identity(suffix):
    assert not macbook_title_facts("MacBook Pro M5 MDE34 24GB 1TB SSD" + suffix)


def test_a_conflicting_manufacturer_part_is_not_treated_as_a_merchant_sku():
    source, record = retailer_record(
        "one", "MacBook Pro M5 MDE34 24GB 1TB SSD", merchant_code="MDE64"
    )
    (variant,) = ingest_record(source, record)
    match_variant(variant)
    variant.refresh_from_db()
    assert variant.product_id is None
    assert variant.model == "mde64"


def test_reprocessing_keeps_the_observation_time_and_old_offer_link(client):
    source, record = retailer_record("one", "MacBook Pro M5 MDE34 24GB 1TB SSD")
    observed_at = timezone.now() - timedelta(hours=2)
    with patch("ingestion.services.materialize_macbook_identity"):
        (old,) = ingest_record(source, record, observed_at=observed_at)
    offer = old.offers.get()
    snapshot = offer.observations.get().snapshot
    with pytest.raises(RecordError):
        ingest_record(
            source,
            {**snapshot.raw_data, "title": "changed"},
            observed_at=observed_at,
            replay_snapshot_id=snapshot.pk,
        )

    (corrected,) = ingest_record(
        source, snapshot.raw_data, observed_at=observed_at, replay_snapshot_id=snapshot.pk
    )
    old.refresh_from_db()
    new_offer = corrected.offers.get()
    assert not old.is_current and corrected.is_current
    assert new_offer.price_toman == offer.price_toman
    assert new_offer.last_seen_at == new_offer.observations.get().observed_at == observed_at
    assert offer.observations.get().snapshot_id == snapshot.pk
    response = client.get(reverse("offer", args=[offer.pk]))
    assert response.status_code == 302
    assert response.url == reverse("offer", args=[new_offer.pk])

    (refreshed,) = ingest_record(source, record)
    assert refreshed.pk == corrected.pk
    assert client.get(reverse("offer", args=[offer.pk])).status_code == 302
