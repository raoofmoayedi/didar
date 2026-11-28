from copy import deepcopy
from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from django.utils import timezone

from catalog.models import Category, PageSnapshot, Source, Store
from ingestion.approved_identity_mapping import approved_identity_claims, normalize_source_label
from ingestion.services import ingest_record
from matching.llm_label_mapping import label_mapping_payload, validate_mappings
from matching.services import match_variant

pytestmark = pytest.mark.django_db


@pytest.fixture
def proposal():
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="label-review", name="Seller")
    source = Source.objects.create(
        store=store, key="source-label-review", adapter="jsonld", base_url="https://shop.example"
    )
    row = {
        "label": "گنجایش نگهداری فایل",
        "value": "۲۵۶ گیگابایت",
        "source": "schema.product.additionalProperty[0]",
    }
    record = {
        "external_id": "phone",
        "url": "https://shop.example/phone",
        "title": "Phone X",
        "category": "phone",
        "brand": "example",
        "model": "x",
        "variants": [
            {"external_id": "sku", "price": 100, "currency": "IRT", "_selected_properties": [row]}
        ],
    }
    variant = ingest_record(source, record)[0]
    _, permitted, context = label_mapping_payload(variant, ["storage_gb"])
    mapping = next(iter(permitted.values()))
    validated = validate_mappings({"mappings": [mapping]}, permitted, variant)
    review = match_variant(variant, use_llm=False)
    assert mapping in review.evidence["label_mapping_candidates"]["mappings"]
    assert validated["mappings"] == [mapping]
    assert review.evidence["label_mapping_candidates"]["source"] == context
    return source, variant, review, row, mapping


def test_recorded_mapping_approval_reuses_selected_value_on_later_crawls(proposal):
    source, variant, review, row, mapping = proposal
    output = StringIO()
    call_command(
        "approve_identity_label_mapping",
        review_id=review.pk,
        label=mapping["label"],
        field=mapping["field"],
        stdout=output,
    )
    source.refresh_from_db()
    saved = source.config["identity_label_map"]["phone"][normalize_source_label(row["label"])]
    assert saved["field"] == "storage_gb" and saved["review_id"] == review.pk
    assert (
        saved["snapshot_hash"]
        == review.evidence["label_mapping_candidates"]["source"]["content_hash"]
    )
    claims = approved_identity_claims("phone", [row], source.config, "selected")
    assert claims[0]["field"] == "storage_gb" and claims[0]["value"] == 256
    variant.refresh_from_db()
    assert "storage_gb" not in variant.attributes and variant.product_id is None
    call_command(
        "approve_identity_label_mapping",
        review_id=review.pk,
        label=mapping["label"],
        field=mapping["field"],
        stdout=output,
    )
    assert "already approved" in output.getvalue()


def test_stale_or_unrecorded_mapping_cannot_change_source_config(proposal):
    source, _, review, _, mapping = proposal
    with pytest.raises(CommandError):
        call_command(
            "approve_identity_label_mapping",
            review_id=review.pk,
            label="another label",
            field=mapping["field"],
        )
    review.evidence["label_mapping_candidates"]["source"]["content_hash"] = "stale"
    review.save(update_fields=["evidence"])
    with pytest.raises(CommandError):
        call_command(
            "approve_identity_label_mapping",
            review_id=review.pk,
            label=mapping["label"],
            field=mapping["field"],
        )
    source.refresh_from_db()
    assert "identity_label_map" not in source.config


def test_price_only_recrawl_does_not_invalidate_unchanged_mapping(proposal):
    source, variant, review, row, mapping = proposal
    original = review.evidence["label_mapping_candidates"]["source"]
    record = deepcopy(PageSnapshot.objects.get(pk=original["snapshot_id"]).raw_data)
    record["variants"][0]["price"] = 200
    updated = ingest_record(source, record, observed_at=timezone.now() + timedelta(seconds=1))[0]
    assert updated.pk == variant.pk
    assert updated.status == "review"
    _, _, current = label_mapping_payload(updated, ["storage_gb"])
    assert current["content_hash"] != original["content_hash"]
    call_command(
        "approve_identity_label_mapping",
        review_id=review.pk,
        label=mapping["label"],
        field=mapping["field"],
    )
    source.refresh_from_db()
    saved = source.config["identity_label_map"]["phone"][normalize_source_label(row["label"])]
    assert saved["snapshot_hash"] == original["content_hash"]
    assert saved["verified_snapshot_hash"] == current["content_hash"]


def test_changed_selected_evidence_requires_new_mapping_review(proposal):
    source, variant, review, _, mapping = proposal
    original = review.evidence["label_mapping_candidates"]["source"]
    record = deepcopy(PageSnapshot.objects.get(pk=original["snapshot_id"]).raw_data)
    record["variants"][0]["_selected_properties"][0]["value"] = "512 GB"
    updated = ingest_record(source, record, observed_at=timezone.now() + timedelta(seconds=1))[0]
    assert updated.pk == variant.pk and updated.status == "unmatched"
    with pytest.raises(CommandError):
        call_command(
            "approve_identity_label_mapping",
            review_id=review.pk,
            label=mapping["label"],
            field=mapping["field"],
        )
    source.refresh_from_db()
    assert "identity_label_map" not in source.config


def test_web_approval_requires_permission_to_change_source(proposal, client):
    source, _, review, _, mapping = proposal
    user = get_user_model().objects.create_user(username="review-only", is_staff=True)
    client.force_login(user)
    url = reverse("review_label_mapping", args=[review.pk])
    data = {"label": mapping["label"], "field": mapping["field"]}
    assert client.post(url, data).status_code == 403
    source.refresh_from_db()
    assert "identity_label_map" not in source.config
    owner = get_user_model().objects.create_user(
        username="catalog-admin", is_staff=True, is_superuser=True
    )
    client.force_login(owner)
    detail = client.get(reverse("review_detail", args=[review.pk]))
    assert detail.status_code == 200 and detail.context["can_approve_label_mapping"]
    assert client.post(url, data).status_code == 302
    source.refresh_from_db()
    assert (
        source.config["identity_label_map"]["phone"][normalize_source_label(mapping["label"])][
            "approved_by"
        ]
        == owner.pk
    )
