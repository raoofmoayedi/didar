import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from catalog.macbook import macbook_title_facts
from catalog.models import CatalogProduct, Category, Source, Store
from ingestion.crawlers import JSONLDCrawler
from ingestion.money import RecordError
from ingestion.services import ingest_record
from matching.services import match_variant

pytestmark = pytest.mark.django_db


def retailer_record(
    slug,
    title,
    *,
    merchant_code=None,
    selected_group=False,
    properties=None,
    model=None,
    description=None,
):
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
    if model:
        node["model"] = model
    if description:
        node["description"] = description
    if properties:
        node["additionalProperty"] = [
            {"@type": "PropertyValue", "name": label, "value": value} for label, value in properties
        ]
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
    assert CatalogProduct.objects.count() == 4
    assert rows[0].product_id is not None
    assert {r.product_id for r in rows[:3]} == {rows[0].product_id}
    separate_ids = {r.product_id for r in rows[3:]}
    assert None not in separate_ids
    assert len(separate_ids) == 3 and rows[0].product_id not in separate_ids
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


def test_short_laptop_table_labels_supply_the_missing_matching_specs():
    first, title = retailer_record("first", "MacBook Pro MX2X3 M4 Pro 24 GB RAM 512GB SSD")
    second, table = retailer_record(
        "second",
        "MacBook Pro MX2X3 M4 Pro",
        properties=[("رم", "24 GB"), ("هارد", "512GB SSD Storage")],
    )
    (left,) = ingest_record(first, title)
    (right,) = ingest_record(second, table)
    assert right.attributes["ram_gb"] == 24
    assert right.attributes["storage_gb"] == right.attributes["ssd_gb"] == 512
    assert right.attributes["disk_type"] == "ssd"
    match_variant(right)
    left.refresh_from_db()
    right.refresh_from_db()
    assert left.product_id and left.product_id == right.product_id


def test_selected_description_with_same_retail_part_supplies_macbook_identity():
    first, record = retailer_record("first", "MacBook Pro M5 MJ3D4 32GB 1TB SSD")
    left = ingest_record(first, record)[0]
    second, record = retailer_record(
        "second",
        "Apple MacBook Pro 14 MJ3D4",
        model="MJ3D4",
        description=(
            "لپ تاپ اپل مدل مک بوک پرو MJ3 D4 با مشخصات Apple MacBook Pro MJ3D4 "
            "Apple M5 Chip 32GB 1TB SSD And Apple Graphics with 14.2 Inch Display "
            "پردازنده مرکزی: Apple M5 Chip حافظه RAM: ظرفیت: 32 گیگابایت "
            "حافظه داخلی: ظرفیت: 1 ترابایت"
        ),
    )
    right = ingest_record(second, record)[0]
    match_variant(right)
    left.refresh_from_db()
    right.refresh_from_db()
    assert left.product_id and left.product_id == right.product_id
    assert right.attributes["ram_gb"] == 32
    assert right.attributes["storage_gb"] == 1024


@pytest.mark.parametrize(
    "description",
    [
        "Apple MacBook Pro MJ3E4 M5 32GB 1TB SSD",
        "Apple MacBook Pro MJ3D4 M5 32GB 1TB SSD or 512GB SSD",
        "Apple MacBook Pro MJ3D4 M5 32GB 1TB SSD bundle",
    ],
)
def test_conflicting_description_cannot_certify_a_retail_part(description):
    source, record = retailer_record(
        "conflict", "Apple MacBook Pro 14 MJ3D4", model="MJ3D4", description=description
    )
    row = ingest_record(source, record)[0]
    assert not row.attributes.get("macbook_retail_unit")


def test_macbook_finish_conflict_keeps_the_conflicting_offer_out_of_existing_group():
    title = "MacBook Pro M5 MJ3D4 32GB 1TB SSD"
    rows = []
    for index, suffix in enumerate((" رنگ مشکی فضایی", "", " Silver", " Space Black")):
        source, record = retailer_record(f"seller-{index}", title + suffix)
        (variant,) = ingest_record(source, record)
        rows.append(variant)
        if index == 1:
            match_variant(rows[0])
    match_variant(rows[3])
    match_variant(rows[2])
    for row in rows:
        row.refresh_from_db()
    product = CatalogProduct.objects.get()
    assert product.attributes["macbook_finish"] == "space black"
    assert {rows[i].product_id for i in (0, 1, 3)} == {product.pk}
    assert rows[2].product_id is None
    assert rows[2].reviews.get(status="pending").reason == "exact_canonical_reverification"


def test_unknown_macbook_finish_cannot_bridge_two_conflicting_finishes():
    title = "MacBook Pro M5 MJ3D4 32GB 1TB SSD"
    for index, suffix in enumerate((" Space Black", " Silver", "")):
        source, record = retailer_record(f"seller-{index}", title + suffix)
        (variant,) = ingest_record(source, record)
    match_variant(variant)
    assert not CatalogProduct.objects.exists()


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

    from ingestion.services import materialize_selected_claims

    def reparse_claims(category, item, config):
        materialize_selected_claims(category, item, config)
        item["_selected_identity"].append(
            {"field": "screen_inches", "value": 14.2, "source": "html.product.table", "raw": "14.2"}
        )

    new_offer.refresh_from_db()
    snapshot = new_offer.observations.order_by("-observed_at", "-pk").first().snapshot
    with patch("ingestion.services.materialize_selected_claims", side_effect=reparse_claims):
        (latest,) = ingest_record(
            source,
            snapshot.raw_data,
            observed_at=new_offer.last_seen_at,
            replay_snapshot_id=snapshot.pk,
        )
    url = reverse("offer", args=[latest.offers.get().pk])
    for previous in (offer, new_offer):
        response = client.get(reverse("offer", args=[previous.pk]))
        assert response.status_code == 302 and response.url == url
