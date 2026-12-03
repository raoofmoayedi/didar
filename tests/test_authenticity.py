from copy import deepcopy
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from catalog.models import Category, Offer, PriceObservation, Source, Store
from catalog.profiles import authenticity_attributes, identity_key
from catalog.services.pricing import catalog_sellers, price_history, price_summary
from ingestion.services import ingest_record
from matching.features import hard_conflicts
from matching.services import (
    approve_match,
    create_product_from_variant,
    match_variant,
    merge_products,
)


@pytest.mark.parametrize(
    "suffix",
    [
        "- های کپی",
        "- های‌کپی",
        "(هایکپی)",
        "غیر اصل",
        "غیراصلی",
        "فیک",
        "High-Copy",
        "replica",
    ],
)
def test_explicit_copy_claim_is_identity_evidence(suffix):
    assert authenticity_attributes({}, "R50i " + suffix) == {"authenticity": "replica"}
    assert authenticity_attributes({}, "R50i NC A3959") == {}
    assert authenticity_attributes({}, "هندزفری کیو سی وای T13 اصل") == {}


@pytest.fixture
def catalog(db):
    Category.objects.create(slug="audio", name="هدفون")
    store = Store.objects.create(slug="merchant", name="Merchant")
    source = Source.objects.create(
        store=store,
        key="merchant",
        adapter="technolife",
        base_url="https://www.technolife.com",
        config={"allow_structured_identity": True},
    )
    original = {
        "external_id": "original",
        "url": "https://www.technolife.com/product-50614/",
        "category": "audio",
        "brand": "anker",
        "model": "soundcore r50i nc a3959",
        "title": "هندزفری انکر R50i NC A3959",
        "attributes": {
            "connection": "bluetooth",
            "anc": True,
            "package": "standard",
            "source_identity": {
                "adapter": "technolife",
                "version": 1,
            },
        },
        "variants": [
            {
                "external_id": "seller",
                "price": 3500000,
                "currency": "IRT",
                "condition": "new",
                "availability": "in_stock",
                "_selected_identity": [
                    {"field": "connection", "raw": "bluetooth", "source": "fixture.selected"},
                    {"field": "anc", "raw": True, "source": "fixture.selected"},
                    {"field": "package", "raw": "standard", "source": "fixture.selected"},
                ],
            }
        ],
    }
    replica = deepcopy(original)
    replica.update(external_id="replica", url="https://www.technolife.com/product-314415/")
    replica["title"] += " - های کپی"
    replica["variants"][0]["price"] = 2130000
    normal = ingest_record(source, original)[0]
    match_variant(normal, use_llm=False)
    normal.refresh_from_db()
    return source, original, replica, normal.product


def test_same_model_copy_goes_to_review_and_cannot_be_approved_into_original(catalog):
    source, _, replica, original = catalog
    variant = ingest_record(source, replica)[0]
    task = match_variant(variant, use_llm=False)
    variant.refresh_from_db()
    assert task.reason == "replica_requires_review"
    assert variant.product_id is None
    assert "authenticity" in hard_conflicts(variant, original)
    assert variant.identity_hash != original.identity_key
    with pytest.raises(ValidationError, match="authenticity"):
        approve_match(variant, original)
    assert price_summary(original)["min_price"] == 3500000


def test_explicitly_separate_replica_cannot_be_merged_with_original(catalog):
    source, _, replica, original = catalog
    variant = ingest_record(source, replica)[0]
    copy_product = create_product_from_variant(variant)
    assert copy_product.pk != original.pk
    assert copy_product.attributes["authenticity"] == "replica"
    with pytest.raises(ValidationError):
        merge_products(copy_product, original)


@pytest.mark.parametrize("evidence", ["title", "attributes", "page"])
def test_legacy_mislink_never_leaks_into_price_history_sellers_or_offer_urls(
    client, catalog, evidence
):
    source, _, replica, original = catalog
    variant = ingest_record(source, replica)[0]
    # Reproduce the legacy error, including absence of the newly extracted attribute.
    if evidence != "attributes":
        variant.attributes.pop("authenticity")
    if evidence != "title":
        variant.title = "R50i NC A3959"
    if evidence != "page":
        variant.page.title = "R50i NC A3959"
        variant.page.save(update_fields=["title"])
    variant.product = original
    variant.save()
    offer = variant.offers.get()
    assert PriceObservation.objects.filter(offer=offer).exists()
    assert price_summary(original)["min_price"] == 3500000
    assert [r["price"] for r in price_history(original)] == [3500000]
    assert len(catalog_sellers([original])[original.pk]) == 1
    # The optimized store list must enforce the same replica boundary.
    store_page = client.get(reverse("store", args=[source.store.slug]))
    assert store_page.status_code == 200
    assert offer.pk not in {row.pk for row in store_page.context["page_obj"]}
    from catalog.services.observed_pricing import (
        public_observed_offer_subset,
        public_observed_offers,
        store_observed_offer_ids,
    )
    from catalog.services.visibility import public_visibility_scope

    with public_visibility_scope():
        reference = public_observed_offers().filter(seller=source.store).order_by("-last_seen_at", "pk")
        assert store_observed_offer_ids(source.store) == list(
            reference.values_list("pk", flat=True)
        )
        assert [row.pk for row in public_observed_offer_subset(seller=source.store)] == list(
            reference.order_by("pk").values_list("pk", flat=True)
        )
        assert not public_observed_offer_subset(pk=offer.pk)
    assert client.get(reverse("offer", args=[offer.pk])).status_code == 404
    assert client.post(reverse("visit_offer", args=[offer.pk])).status_code == 404
    data = client.get(reverse("api_product", args=[original.pk])).json()
    assert data["min_price"] == 3500000
    assert all(o["price"] == 3500000 for o in data["offers"])


def test_reparse_versions_copy_identity_without_rewriting_price_evidence(catalog):
    source, _, replica, original = catalog
    old_record = deepcopy(replica)
    old_record["title"] = "R50i NC A3959"
    old = ingest_record(source, old_record)[0]
    old.product = original
    old.save()
    evidence_ids = list(PriceObservation.objects.values_list("pk", flat=True))
    current = ingest_record(
        source, replica, observed_at=old.offers.get().last_seen_at + timedelta(microseconds=1)
    )[0]
    old.refresh_from_db()
    assert not old.is_current and current.revision == old.revision + 1
    assert current.product_id is None
    assert PriceObservation.objects.filter(pk__in=evidence_ids).count() == len(evidence_ids)
    assert Offer.objects.get(variant=old).availability == "discontinued"
    assert price_summary(original)["min_price"] == 3500000
    assert [r["price"] for r in price_history(original)] == [3500000]


def test_unmarked_identity_keys_remain_compatible():
    attrs = {"connection": "bluetooth", "package": "standard"}
    normal = identity_key("audio", "anker", "r50i", attrs)
    assert normal != identity_key("audio", "anker", "r50i", {**attrs, "authenticity": "replica"})

def test_store_rechecks_selected_offer_after_prepared_membership_changes(catalog, settings):
    from catalog.services.observed_pricing import store_observed_offer_page
    from catalog.services.visibility import (
        _prepared_visibility,
        public_visibility_scope,
        scoped_compatible_variants,
    )

    source, _, _, product = catalog
    variant = product.variants.first()
    offer = variant.offers.first()
    settings.CATALOG_PUBLIC_CACHE_SECONDS = 30
    _prepared_visibility.clear()
    try:
        with public_visibility_scope(prepare=True):
            assert (variant.pk, product.pk) in scoped_compatible_variants([product.pk])
        variant.attributes = {**variant.attributes, "authenticity": "replica"}
        variant.save(update_fields=["attributes"])
        with public_visibility_scope(use_prepared=True):
            page = store_observed_offer_page(source.store, 1)
            assert offer.pk not in {row.pk for row in page}
    finally:
        _prepared_visibility.clear()
