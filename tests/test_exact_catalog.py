import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.urls import reverse

from catalog.models import (
    BaseProduct,
    Category,
    MatchDecision,
    MatchLabel,
    Offer,
    ReviewTask,
    Source,
    Store,
)
from catalog.profiles import identity_key
from catalog.services.observed_pricing import observed_price_quotes
from catalog.services.pricing import price_history, price_summaries, price_summary
from ingestion.identity_evidence import selected_claim
from ingestion.services import ingest_record
from matching.exact_catalog import exact_identity_for
from matching.services import match_variant
from matching.tasks import match_pending_variants

pytestmark = pytest.mark.django_db


@pytest.fixture
def make_variant():
    Category.objects.create(slug="phone", name="Phone")
    Category.objects.create(slug="clothing", name="Clothing")

    def make(
        store_key,
        *,
        sku="sku",
        category="phone",
        registration="registered",
        omit=(),
        price=1500000,
        **changes,
    ):
        store, _ = Store.objects.get_or_create(slug=store_key, defaults={"name": store_key})
        source, _ = Source.objects.get_or_create(
            key=store_key,
            defaults={
                "store": store,
                "adapter": "jsonld",
                "base_url": f"https://{store_key}.example",
            },
        )
        if category == "phone":
            brand, model = "samsung", "galaxy a17 4g"
            attrs = {
                "storage_gb": 128,
                "ram_gb": 6,
                "network": "4g",
                "package": "standard",
                "sim_configuration": "dual_physical",
                "registration": registration,
            }
        else:
            brand, model = "example", "article 3928"
            attrs = {
                "garment_type": "tshirt",
                "size": "L",
                "size_system": "alpha",
                "colorway": "black",
                "article_number": "ART-3928",
                "pack_count": 1,
                "package": "standard",
            }
        attrs.update(changes)
        for field in omit:
            attrs.pop(field, None)
        record = {
            "external_id": sku,
            "url": f"{source.base_url}/{sku}",
            "title": model,
            "category": category,
            "brand": brand,
            "model": model,
            "attributes": {},
            "variants": [
                {
                    "external_id": sku,
                    "price": price,
                    "currency": "IRT",
                    "availability": "in_stock",
                    "condition": "new",
                    "_selected_entity": {
                        "brand": brand,
                        "model": model,
                        "title": model,
                        "source": "fixture.selected_sku",
                    },
                    "_selected_identity": [
                        selected_claim(field, value, "fixture.selected_sku")
                        for field, value in attrs.items()
                    ],
                }
            ],
        }
        return ingest_record(source, record)[0]

    return make


def test_independent_exact_peers_form_one_canonical_and_remain_idempotent(make_variant):
    left = make_variant("left")
    assert match_variant(left, use_llm=False).reason == "exact_peer_required"
    right = make_variant("right")
    decision = match_variant(right, use_llm=False)
    assert isinstance(decision, MatchDecision)
    left.refresh_from_db()
    right.refresh_from_db()
    assert left.product_id == right.product_id == decision.product_id
    product = decision.product
    assert product.identity_key == exact_identity_for(left).key
    assert product.attributes["identity_contract"] == "exact-v2"
    assert price_summary(product)["store_count"] == 2
    assert not MatchLabel.objects.exists()
    assert match_variant(left, use_llm=False).product_id == product.pk
    assert BaseProduct.objects.count() == 1
    assert MatchDecision.objects.count() == 2
    third = make_variant("third")
    assert match_variant(third, use_llm=False).product_id == product.pk
    assert price_summary(product)["store_count"] == 3


def test_registration_is_identity_and_price_scope(make_variant):
    registered = make_variant("left")
    make_variant("right")
    p1 = match_variant(registered, use_llm=False).product
    unregistered = make_variant("left", sku="different", registration="unregistered")
    make_variant("right", sku="different", registration="unregistered")
    p2 = match_variant(unregistered, use_llm=False).product
    assert p1.pk != p2.pk and p1.family_id == p2.family_id
    assert p1.attributes["registration"] == "registered"
    assert p2.attributes["registration"] == "unregistered"
    assert price_summary(p1)["store_count"] == price_summary(p2)["store_count"] == 2
    Offer.objects.filter(variant=unregistered).update(registration="registered", price_toman=1)
    assert price_summary(p2, registration="any")["min_price"] == 1500000
    assert price_summaries([p1, p2], registration="any")[p2.pk]["offer_count"] == 1
    assert len(observed_price_quotes([p1, p2])[p2.pk]) == 1
    assert price_summary(p2, registration="registered")["offer_count"] == 0

    # A corrupt legacy assignment must not pollute the current or historical price.
    registered.product = p2
    type(registered).objects.filter(pk=registered.pk).update(product=p2)
    assert price_summary(p2, registration="any")["offer_count"] == 1
    assert price_history(p2, registration="any")[0]["price"] == 1500000
    assert price_history(p2, registration="registered") == []


def test_inconsistent_historical_member_cannot_contribute_price(make_variant):
    left = make_variant("left")
    make_variant("right")
    product = match_variant(left, use_llm=False).product
    other_capacity = make_variant("third", storage_gb=256, price=1)
    type(other_capacity).objects.filter(pk=other_capacity.pk).update(product=product)
    assert price_summary(product)["min_price"] == 1500000
    assert price_summaries([product])[product.pk]["min_price"] == 1500000
    assert len(observed_price_quotes([product])[product.pk]) == 2
    assert price_history(product)[0]["price"] == 1500000


@pytest.mark.parametrize("field", ["ram_gb", "sim_configuration", "registration"])
def test_missing_required_phone_identity_never_auto_merges(make_variant, field):
    left = make_variant("left", omit=(field,))
    make_variant("right", omit=(field,))
    review = match_variant(left, use_llm=False)
    assert review.reason == "exact_identity_incomplete"
    assert field in review.evidence["missing"]
    assert not BaseProduct.objects.exists()


def test_same_source_store_is_not_independent_corroboration(make_variant):
    left = make_variant("left")
    make_variant("left", sku="other")
    review = match_variant(left, use_llm=False)
    assert review.reason == "exact_peer_required"
    assert review.evidence["independent_store_count"] == 1


@pytest.mark.parametrize(
    "change", [{"size": "M"}, {"colorway": "white"}, {"article_number": "ART-9999"}]
)
def test_clothing_variants_remain_distinct(make_variant, change):
    left = make_variant("left", category="clothing")
    make_variant("right", category="clothing", **change)
    assert match_variant(left, use_llm=False).reason == "exact_peer_required"
    make_variant("third", category="clothing")
    product = match_variant(left, use_llm=False).product
    assert product.variants.count() == 2
    assert product.attributes["colorway"] == "مشکی"
    assert product.attributes["size"] == "l"


def test_clothing_color_aliases_match_and_family_displays_independent_sizes_and_colors(
    make_variant, client
):
    first = make_variant("left", category="clothing", colorway="black", price=1000000)
    make_variant("right", category="clothing", colorway="مشکی", price=1200000)
    black = match_variant(first, use_llm=False).product
    assert black.variants.count() == 2
    assert black.attributes["colorway"] == "مشکی"
    white_source = make_variant(
        "left", category="clothing", sku="white", colorway="white", price=2000000
    )
    make_variant("right", category="clothing", sku="white", colorway="سفید", price=2200000)
    white = match_variant(white_source, use_llm=False).product
    smaller_source = make_variant("left", category="clothing", sku="small", size="M", price=1500000)
    make_variant("right", category="clothing", sku="small", size="M", price=1700000)
    smaller = match_variant(smaller_source, use_llm=False).product
    assert len({black.pk, white.pk, smaller.pk}) == 3
    assert black.family_id == white.family_id == smaller.family_id

    listing = client.get(reverse("search"), {"category": "clothing"})
    cards = list(listing.context["page_obj"])
    assert len(cards) == 1
    card = cards[0]
    assert set(card.clothing_family_sizes) == {"l", "m"}
    assert set(card.clothing_family_colors) == {"مشکی", "سفید"}
    assert card.display_price == 1000000
    detail = client.get(reverse("product", args=[black.pk]), {"color": "مشکی"})
    options = {option["id"]: option for option in detail.context["family_variants"]}
    assert options[white.pk]["price"] == 2000000
    selected_white = client.get(options[white.pk]["url"])
    assert selected_white.context["product"].selected_color == "سفید"
    assert selected_white.context["summary"]["min_price"] == 2000000


def test_equivalent_historical_clothing_color_key_requires_reverification(make_variant):
    new = make_variant("left", category="clothing", colorway="black")
    make_variant("right", category="clothing", colorway="مشکی")
    old_attrs = {**new.attributes, "colorway": "black"}
    old = BaseProduct.objects.create(
        category=new.category,
        title=new.title,
        brand=new.brand,
        model=new.model,
        attributes=old_attrs,
        identity_key=identity_key("clothing", new.brand, new.model, old_attrs),
    )
    review = match_variant(new, use_llm=False)
    assert review.reason == "exact_canonical_reverification"
    assert review.suggested_product_id == old.pk
    assert BaseProduct.objects.count() == 1


def test_deferred_peer_cannot_be_reassigned_by_another_store(make_variant):
    left = make_variant("left")
    review = match_variant(left, use_llm=False)
    review.status = "deferred"
    review.save(update_fields=["status"])
    right = make_variant("right")
    assert match_variant(right, use_llm=False).reason == "exact_peer_required"
    assert match_variant(left, use_llm=False).pk == review.pk
    assert not BaseProduct.objects.exists()


def test_llm_extracted_identity_is_review_evidence_only(make_variant, monkeypatch):
    variant = make_variant("left", omit=("registration",))
    extraction = {
        "fields": {"registration": "registered"},
        "evidence": {"registration": {"quote": "registered"}},
    }
    calls = []

    def extract(current, missing_fields=None, *, include_existing=False):
        calls.append((current.pk, set(missing_fields or []), include_existing))
        return extraction, "fixture"

    monkeypatch.setattr("matching.exact_catalog.extract_identity_evidence", extract)
    review = match_variant(variant)
    assert calls == [(variant.pk, {"registration"}, False)]
    assert review.evidence["llm_extracted_evidence"] == extraction
    variant.refresh_from_db()
    assert "registration" not in variant.attributes
    assert variant.product_id is None and not BaseProduct.objects.exists()


def test_complete_exact_match_uses_no_model_calls(make_variant, monkeypatch):
    initiating = make_variant("left")
    peer = make_variant("right")

    def unexpected(*args, **kwargs):
        pytest.fail("Deterministic exact matching does not require a model call.")

    for function in ("extract_identity_evidence", "suggest_identity_label_mappings", "adjudicate"):
        monkeypatch.setattr(f"matching.exact_catalog.{function}", unexpected)
    decision = match_variant(initiating)
    assert isinstance(decision, MatchDecision)
    peer.refresh_from_db()
    assert peer.product_id == decision.product_id
    later = make_variant("third")
    assert match_variant(later).product_id == decision.product_id
    assert BaseProduct.objects.count() == 1


def test_complete_exact_match_can_explicitly_run_full_identity_audit(make_variant, monkeypatch):
    initiating = make_variant("left")
    peer = make_variant("right")
    calls = []

    def audit(variant, **kwargs):
        calls.append((variant.pk, kwargs))
        return {"fields": {"storage_gb": 128}, "source": {"variant_id": variant.pk}}, "fixture"

    monkeypatch.setattr("matching.exact_catalog.extract_identity_evidence", audit)
    decision = match_variant(initiating, use_llm=True, full_llm_analysis=True)
    assert isinstance(decision, MatchDecision)
    assert calls == [(initiating.pk, {"include_existing": True})]
    assert decision.evidence["llm_extraction_status"] == "llm_complete"
    assert decision.evidence["llm_extracted_evidence"]["source"]["variant_id"] == initiating.pk
    peer_decision = MatchDecision.objects.get(variant=peer)
    assert "llm_extracted_evidence" not in peer_decision.evidence
    assert peer_decision.evidence["llm_extraction_status"] == "llm_not_initiating_variant"
    assert BaseProduct.objects.count() == 1


def test_complete_identity_without_snapshot_cannot_auto_merge(make_variant, monkeypatch):
    variant = make_variant("left")
    make_variant("right")
    monkeypatch.setattr(
        "matching.exact_catalog.evidence_snapshot_for_variant", lambda *_: {"status": "missing"}
    )
    assert match_variant(variant, use_llm=False).reason == "exact_source_evidence_missing"
    assert not BaseProduct.objects.exists()


def test_audit_and_review_recheck_are_bounded_and_audit_is_read_only(make_variant):
    variant = make_variant("left")
    match_variant(variant, use_llm=False)
    make_variant("right")
    output = StringIO()
    call_command("audit_exact_catalog", stdout=output)
    data = json.loads(output.getvalue())
    assert data["complete_independent_groups"] == 1
    assert data["source_evidence_verified"] == 2
    assert not BaseProduct.objects.exists()
    assert ReviewTask.objects.filter(status="pending").count() == 1
    result = match_pending_variants(limit=1, use_llm=False, include_reviewed=True)
    assert result == {"processed": 1, "selected": 1}
    assert BaseProduct.objects.count() == 1
    assert MatchDecision.objects.count() == 2


def test_audit_preview_separates_ready_groups_from_blocked_or_out_of_scope_rows(make_variant):
    first = make_variant("left")
    second = make_variant("right")
    incomplete = make_variant("incomplete", omit=("registration",))
    make_variant("single", storage_gb=256)
    deferred = make_variant("left", sku="deferred", storage_gb=512)
    review = match_variant(deferred, use_llm=False)
    review.status = "deferred"
    review.save(update_fields=["status"])
    make_variant("right", sku="another", storage_gb=512)

    output = StringIO()
    call_command("audit_exact_catalog", stdout=output)
    data = json.loads(output.getvalue())
    preview = data["matching_preview"]
    assert data["scope"]["all_current_in_scope_scanned"] is True
    assert data["by_category"]["phone"]["scanned"] == 6
    assert data["by_source"]["left"]["complete_identity"] == 2
    assert data["missing_or_invalid_fields"]["phone.registration"] == 1
    assert preview["variants_by_outcome"] == {
        "would_create": 2,
        "exact_peer_required": 2,
        "deferred_preserved": 1,
        "exact_identity_incomplete": 1,
    }
    assert preview["groups_by_outcome"] == {"would_create": 1, "exact_peer_required": 2}
    assert preview["candidate_group_examples"][0]["variant_ids"] == [first.pk, second.pk]
    assert any(row["variant_id"] == incomplete.pk for row in preview["blocked_variant_examples"])
    assert not BaseProduct.objects.exists()
    assert not MatchDecision.objects.exists()
    assert ReviewTask.objects.filter(status="deferred").count() == 1

    limited = StringIO()
    call_command("audit_exact_catalog", limit=1, example_limit=0, stdout=limited)
    data = json.loads(limited.getvalue())
    assert data["scope"]["all_current_in_scope_scanned"] is False
    assert data["matching_preview"]["variants_by_outcome"] == {"exact_peer_required": 1}
    assert data["matching_preview"]["candidate_group_examples"] == []


def test_audit_preview_distinguishes_existing_catalog_from_legacy_color_candidate(make_variant):
    left = make_variant("left")
    make_variant("right")
    product = match_variant(left, use_llm=False).product
    unlinked = make_variant("another")
    clothing = make_variant("left", category="clothing", sku="shirt", colorway="black")
    legacy_attrs = {**clothing.attributes, "colorway": "black"}
    legacy = BaseProduct.objects.create(
        category=clothing.category,
        title=clothing.title,
        brand=clothing.brand,
        model=clothing.model,
        attributes=legacy_attrs,
        identity_key=identity_key("clothing", clothing.brand, clothing.model, legacy_attrs),
    )
    output = StringIO()
    call_command("audit_exact_catalog", stdout=output)
    preview = json.loads(output.getvalue())["matching_preview"]
    assert preview["variants_by_outcome"] == {
        "linked_identity_verified": 2,
        "would_attach": 1,
        "exact_canonical_reverification": 1,
    }
    examples = {row["outcome"]: row for row in preview["candidate_group_examples"]}
    assert examples["would_attach"]["canonical_candidate_ids"] == [product.pk]
    assert examples["exact_canonical_reverification"]["canonical_candidate_ids"] == [legacy.pk]
    unlinked.refresh_from_db()
    assert unlinked.product_id is None
    assert BaseProduct.objects.count() == 2
    assert MatchDecision.objects.count() == 2


def test_rate_limit_finishes_batch_without_repeating_model_calls(make_variant, monkeypatch):
    from matching.llm import AdjudicationUnavailable

    make_variant("left", omit=("registration",))
    make_variant("right", omit=("registration",))
    calls = []

    def rate_limited(*args, **kwargs):
        calls.append(args)
        raise AdjudicationUnavailable("llm_rate_limited")

    monkeypatch.setattr("matching.exact_catalog.extract_identity_evidence", rate_limited)
    assert match_pending_variants(limit=2) == {"processed": 2, "selected": 2}
    assert len(calls) == 1
    assert ReviewTask.objects.filter(reason="exact_identity_incomplete").count() == 2
    assert not BaseProduct.objects.exists()


def test_adaptive_backlog_can_resume_after_variant_id(make_variant):
    first = make_variant("left", omit=("registration",))
    second = make_variant("right", omit=("registration",))
    match_variant(first, use_llm=False)
    match_variant(second, use_llm=False)
    report = match_pending_variants(
        limit=1, use_llm=False, include_reviewed=True, after_id=first.pk
    )
    assert report == {"processed": 1, "selected": 1, "last_variant_id": second.pk}
    assert match_pending_variants(
        limit=1, use_llm=False, include_reviewed=True, after_id=second.pk
    ) == {"processed": 0, "selected": 0, "last_variant_id": second.pk}


def test_backlog_reports_cursor_before_rate_limit(make_variant, monkeypatch):
    from matching.llm import AdjudicationUnavailable

    first = make_variant("left", omit=("registration",))
    second = make_variant("right", omit=("registration",))

    def rate_limited(*args, **kwargs):
        raise AdjudicationUnavailable("llm_rate_limited")

    monkeypatch.setattr("matching.exact_catalog.extract_identity_evidence", rate_limited)
    report = match_pending_variants(limit=2, include_reviewed=True, after_id=0)
    assert report == {
        "processed": 2,
        "selected": 2,
        "last_variant_id": second.pk,
        "llm_retry_after_id": 0,
    }
    assert ReviewTask.objects.filter(variant=first, status="pending").exists()
