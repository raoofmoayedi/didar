import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.urls import reverse

from catalog.comparison_identity import (
    LEGACY_COMPARISON_CONTRACT,
    NON_IPHONE_PHONE_COMPARISON_CONTRACT,
    PACKAGE_REQUIRED_COMPARISON_CONTRACT,
    canonical_attributes,
    comparison_identity,
)
from catalog.models import (
    CatalogProduct,
    Category,
    MatchDecision,
    MatchLabel,
    Offer,
    PriceRecord,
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
    Category.objects.create(slug="audio", name="Audio")

    def make(
        store_key,
        *,
        sku="sku",
        category="phone",
        registration="registered",
        iphone=False,
        omit=(),
        title=None,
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
            if iphone:
                brand, model = "apple", "iphone 17 pro"
                attrs.update(activation="not_active", part_number="za/a", region="za")
        elif category == "audio":
            brand, model = "example", "studio 701"
            attrs = {"connection": "bluetooth", "anc": True, "package": "standard"}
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
            "title": title or model,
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
    first = match_variant(left, use_llm=False)
    assert isinstance(first, MatchDecision)
    assert first.evidence["independent_store_count"] == 1
    assert price_summary(first.product)["store_count"] == 1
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
    assert CatalogProduct.objects.count() == 1
    assert MatchDecision.objects.count() == 2
    third = make_variant("third")
    assert match_variant(third, use_llm=False).product_id == product.pk
    assert price_summary(product)["store_count"] == 3


def test_explicit_selected_contents_replace_missing_package_label_without_guessing(make_variant):
    left = make_variant("left", omit=("package",), package_signature="USB-C cable, 20W adapter")
    right = make_variant("right", omit=("package",), package_signature="20W adapter / USB-C cable")
    assert left.identity_hash != right.identity_hash  # Immutable source keys stay distinct.
    decision = match_variant(left)
    assert isinstance(decision, MatchDecision)
    assert (
        decision.product.attributes["comparison_contract"] == NON_IPHONE_PHONE_COMPARISON_CONTRACT
    )
    assert "package" not in decision.product.attributes
    assert decision.evidence["package_basis"] == "contents"
    right.refresh_from_db()
    assert right.product_id == decision.product_id
    assert price_summary(decision.product)["store_count"] == 2
    assert len(observed_price_quotes([decision.product])[decision.product_id]) == 2
    different = make_variant("third", omit=("package",), package_signature="USB-C cable")
    other = make_variant("fourth", omit=("package",), package_signature="USB-C cable")
    assert match_variant(different).product_id != decision.product_id
    other.refresh_from_db()
    assert other.product_id == different.__class__.objects.get(pk=different.pk).product_id
    assert CatalogProduct.objects.count() == 2


def test_supplementary_sim_count_does_not_split_valid_phone(make_variant):
    first = make_variant("left")
    second = make_variant("right", sim_count=2)
    assert first.identity_hash != second.identity_hash
    assert exact_identity_for(first).key == exact_identity_for(second).key
    product = match_variant(first).product
    assert product.attributes["sim_count"] == 2
    assert price_summary(product)["store_count"] == 2
    from catalog.services.search import search_products
    from web.views import product_rows

    assert product.pk in {
        result.pk for result in search_products("تعداد سیم کارت", category="phone", mode="lexical")
    }
    assert ("تعداد سیم‌کارت", 2) in product_rows(product)
    assert not any(label == "comparison_contract" for label, _ in product_rows(product))
    contradictory = make_variant("third", sim_count=1)
    assert match_variant(contradictory).reason == "exact_identity_incomplete"
    assert CatalogProduct.objects.count() == 1


def test_unknown_box_matches_standard_box_but_not_unverified_bundle(make_variant):
    first = make_variant("first", omit=("package",))
    second = make_variant("second")
    ambiguous = make_variant("ambiguous", omit=("package",), title="Galaxy A17 bundle")
    product = match_variant(first).product
    second.refresh_from_db()
    ambiguous.refresh_from_db()
    assert first.identity_hash != second.identity_hash
    assert second.product_id == product.pk and ambiguous.product_id is None
    assert "package" not in product.attributes
    assert price_summary(product)["store_count"] == 2
    assert match_variant(ambiguous).reason == "exact_source_evidence_missing"
    different = make_variant("different", package="bundle", package_signature="phone, adapter")
    make_variant("different-two", package="bundle", package_signature="phone, adapter")
    assert match_variant(different).product_id != product.pk


def test_prior_package_required_comparison_remains_usable(make_variant):
    first = make_variant("first")
    old = comparison_identity(
        "phone",
        first.brand,
        first.model,
        first.attributes,
        contract=PACKAGE_REQUIRED_COMPARISON_CONTRACT,
    )
    product = CatalogProduct.objects.create(
        category=first.category,
        title=first.title,
        brand=first.brand,
        model=first.model,
        attributes=canonical_attributes(old),
        identity_key=old.key,
    )
    assert match_variant(first).product_id == product.pk
    assert price_summary(product)["store_count"] == 1
    product.refresh_from_db()
    assert product.identity_key == old.key


def test_selected_manufacturer_part_number_allows_missing_anc(make_variant):
    left = make_variant("left", category="audio", part_number="AX-701")
    right = make_variant("right", category="audio", part_number="AX-701", omit=("anc",))
    product = match_variant(right).product
    left.refresh_from_db()
    assert left.product_id == product.pk
    assert product.attributes["anc"] is True
    assert price_summary(product)["store_count"] == 2


def test_unknown_supplementary_field_cannot_bridge_conflicting_observations(make_variant):
    options = {"category": "audio", "part_number": "AX-701"}
    first = make_variant("first", **options)
    middle = make_variant("middle", omit=("anc",), **options)
    last = make_variant("last", anc=False, **options)
    assert exact_identity_for(first).key == exact_identity_for(middle).key
    assert exact_identity_for(last).key == exact_identity_for(middle).key
    assert match_variant(middle).reason == "exact_canonical_conflict"
    assert not CatalogProduct.objects.exists()


def test_device_barcode_does_not_verify_seller_bundle(make_variant):
    options = {"category": "audio", "gtin": "4006381333931", "omit": ("package", "anc")}
    first = make_variant("left", title="studio 701 bundle", **options)
    ordinary = match_variant(make_variant("right", **options)).product
    assert match_variant(first).reason == "exact_source_evidence_missing"
    first.refresh_from_db()
    assert first.product_id is None
    assert CatalogProduct.objects.count() == 1
    assert ordinary.variants.count() == 1


def test_existing_comparison_key_and_policy_stay_usable(make_variant):
    variant = make_variant("left")
    old = comparison_identity(
        "phone",
        variant.brand,
        variant.model,
        variant.attributes,
        contract=LEGACY_COMPARISON_CONTRACT,
    )
    product = CatalogProduct.objects.create(
        category=variant.category,
        title=variant.title,
        brand=variant.brand,
        model=variant.model,
        attributes=canonical_attributes(old),
        identity_key=old.key,
    )
    assert match_variant(variant).product_id == product.pk
    product.refresh_from_db()
    assert product.identity_key == old.key
    assert product.attributes["comparison_contract"] == LEGACY_COMPARISON_CONTRACT
    assert price_summary(product)["store_count"] == 1


def test_valid_selected_gtin_is_a_distinct_package_basis(make_variant):
    left = make_variant("left", omit=("package",), gtin="4006381333931")
    right = make_variant("right", omit=("package",), gtin="04006381333931")
    product = match_variant(left).product
    assert product.attributes["gtin"] == "04006381333931"
    assert "package" not in product.attributes
    right.refresh_from_db()
    assert right.product_id == product.pk
    invalid = make_variant("third", omit=("package",), gtin="4006381333932")
    separate = match_variant(invalid).product
    assert separate.pk != product.pk
    assert "gtin" not in separate.attributes


def test_clothing_article_quantity_can_certify_package_but_size_and_color_remain_exact(
    make_variant,
):
    first = make_variant("left", category="clothing", omit=("package",), material="cotton")
    second = make_variant("right", category="clothing", omit=("package",))
    product = match_variant(first).product
    assert product.attributes["material"] == "cotton"
    assert "package" not in product.attributes
    second.refresh_from_db()
    assert second.product_id == product.pk
    other_size = make_variant("left", sku="small", category="clothing", omit=("package",), size="S")
    make_variant("right", sku="small", category="clothing", omit=("package",), size="S")
    assert match_variant(other_size).product_id != product.pk
    other_color = make_variant(
        "left", sku="red", category="clothing", omit=("package",), colorway="red"
    )
    make_variant("right", sku="red", category="clothing", omit=("package",), colorway="red")
    assert match_variant(other_color).product_id != product.pk
    assert CatalogProduct.objects.count() == 3


def test_missing_supplement_cannot_bridge_conflicting_materials(make_variant):
    unknown = make_variant("unknown", category="clothing")
    make_variant("cotton", category="clothing", material="cotton")
    make_variant("wool", category="clothing", material="wool")
    review = match_variant(unknown)
    assert review.reason == "exact_canonical_conflict"
    assert "group_conflict" in review.evidence
    assert not CatalogProduct.objects.exists()
    assert not MatchDecision.objects.exists()


def test_later_supplement_is_recorded_and_conflicting_member_is_rejected(make_variant):
    first = make_variant("left", category="clothing")
    make_variant("right", category="clothing")
    product = match_variant(first).product
    third = make_variant("third", category="clothing", material="cotton")
    assert match_variant(third).product_id == product.pk
    product.refresh_from_db()
    assert product.attributes["material"] == "cotton"
    fourth = make_variant("fourth", category="clothing", material="wool", price=1)
    assert isinstance(match_variant(fourth), ReviewTask)
    assert price_summary(product)["store_count"] == 3


def test_recrawl_with_new_supplement_keeps_canonical_and_observation_history(
    make_variant, monkeypatch
):
    first = make_variant("left", price=1500000)
    make_variant("right", price=1750000)
    product = match_variant(first).product
    updated = make_variant("left", sim_count=2, price=1400000)
    first.refresh_from_db()
    assert not first.is_current and updated.pk != first.pk
    assert first.identity_hash != updated.identity_hash
    monkeypatch.setattr("matching.llm.requests.post", lambda *a, **k: pytest.fail("No provider"))
    assert match_pending_variants(variant_ids=[updated.pk], use_llm=True) == {
        "processed": 1,
        "selected": 1,
    }
    updated.refresh_from_db()
    assert updated.product_id == first.product_id == product.pk
    assert price_summary(product)["min_price"] == 1400000
    assert set(
        PriceRecord.objects.filter(offer__variant__product=product).values_list(
            "price_toman", flat=True
        )
    ) == {1400000, 1500000, 1750000}
    # The public chart aggregates the daily minimum, not every raw observation.
    assert price_history(product)[-1]["price"] == 1400000
    assert CatalogProduct.objects.count() == 1


def test_corrupted_supplementary_cohort_cannot_publish_ambiguous_comparison_prices(make_variant):
    first = make_variant("left", category="clothing")
    make_variant("right", category="clothing")
    product = match_variant(first).product
    for seller, material in (("third", "cotton"), ("fourth", "wool")):
        candidate = make_variant(seller, category="clothing", material=material, price=1)
        # Simulate a legacy/database-level invalid membership bypassing matching.
        candidate.product = product
        candidate.status = "matched"
        candidate.save(update_fields=["product", "status"])
    assert price_summary(product)["min_price"] is None
    assert not observed_price_quotes([product])[product.pk]


def test_existing_exact_v2_canonical_is_reused_without_rewriting_history(make_variant):
    first = make_variant("left")
    product = CatalogProduct.objects.create(
        category=first.category,
        brand=first.brand,
        model=first.model,
        title=first.title,
        attributes=first.attributes,
        identity_key=first.identity_hash,
    )
    decision = match_variant(first)
    assert isinstance(decision, MatchDecision) and decision.product_id == product.pk
    product.refresh_from_db()
    assert product.identity_key == first.identity_hash
    assert "comparison_contract" not in product.attributes
    assert price_summary(product)["store_count"] == 1
    assert CatalogProduct.objects.count() == 1


def test_registration_is_identity_and_price_scope(make_variant):
    registered = make_variant("left", iphone=True)
    make_variant("right", iphone=True)
    p1 = match_variant(registered, use_llm=False).product
    unregistered = make_variant("left", sku="different", registration="unregistered", iphone=True)
    make_variant("right", sku="different", registration="unregistered", iphone=True)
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


def test_cached_membership_tracks_identity_changes_and_live_prices(make_variant):
    left = make_variant("left")
    right = make_variant("right")
    product = match_variant(left, use_llm=False).product
    right.refresh_from_db()
    assert right.product_id == product.pk
    assert price_summaries([product])[product.pk]["min_price"] == 1_500_000
    Offer.objects.filter(variant=right).update(price_toman=1_300_000)
    assert price_summaries([product])[product.pk]["min_price"] == 1_300_000
    assert observed_price_quotes([product])[product.pk][0].price_toman == 1_300_000

    # A database-level change to the existing member must invalidate its
    # cached identity even though its primary key and membership link remain.
    type(right).objects.filter(pk=right.pk).update(
        attributes={**right.attributes, "storage_gb": 256}
    )
    assert price_summaries([product])[product.pk]["min_price"] == 1_500_000
    assert [quote.variant_id for quote in observed_price_quotes([product])[product.pk]] == [left.pk]


@pytest.mark.parametrize("field", ["ram_gb", "sim_configuration", "registration"])
def test_missing_required_phone_identity_never_auto_merges(make_variant, field):
    left = make_variant("left", omit=(field,), iphone=field == "registration")
    make_variant("right", omit=(field,), iphone=field == "registration")
    review = match_variant(left, use_llm=False)
    assert review.reason == "exact_identity_incomplete"
    assert field in review.evidence["missing"]
    assert not CatalogProduct.objects.exists()


def test_non_iphone_registration_does_not_block_catalog_or_price(make_variant):
    unknown = make_variant("left", omit=("registration",), price=1000000)
    registered = make_variant("right", price=1200000)
    unregistered = make_variant("third", registration="unregistered", price=1300000)
    product = match_variant(unknown).product
    for row in (unknown, registered, unregistered):
        row.refresh_from_db()
        assert row.product_id == product.pk
    assert "registration" not in product.attributes
    assert product.attributes["comparison_contract"] == NON_IPHONE_PHONE_COMPARISON_CONTRACT
    assert unknown.offers.get().registration == "unknown"
    assert price_summary(product)["min_price"] == 1000000
    assert price_summary(product)["offer_count"] == 3
    assert price_summary(product, registration="registered")["min_price"] == 1200000
    assert price_summaries([product])[product.pk]["offer_count"] == 3
    assert all(offer.comparison_eligible for offer in observed_price_quotes([product])[product.pk])
    assert price_history(product)[0]["price"] == 1000000


def test_same_source_store_creates_one_canonical_with_an_honest_store_count(make_variant):
    left = make_variant("left")
    other = make_variant("left", sku="other")
    decision = match_variant(left, use_llm=False)
    other.refresh_from_db()
    assert other.product_id == decision.product_id
    assert decision.evidence["independent_store_count"] == 1
    assert price_summary(decision.product)["store_count"] == 1
    assert CatalogProduct.objects.count() == 1


@pytest.mark.parametrize(
    "change", [{"size": "M"}, {"colorway": "white"}, {"article_number": "ART-9999"}]
)
def test_clothing_variants_remain_distinct(make_variant, change):
    left = make_variant("left", category="clothing")
    right = make_variant("right", category="clothing", **change)
    product = match_variant(left, use_llm=False).product
    assert match_variant(right, use_llm=False).product_id != product.pk
    third = make_variant("third", category="clothing")
    match_variant(third, use_llm=False)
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
    old = CatalogProduct.objects.create(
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
    assert CatalogProduct.objects.count() == 1


def test_deferred_peer_cannot_be_reassigned_by_another_store(make_variant):
    left = make_variant("left")
    review = ReviewTask.objects.create(
        variant=left, reason="exact_peer_required", status="deferred"
    )
    right = make_variant("right")
    assert isinstance(match_variant(right, use_llm=False), MatchDecision)
    assert match_variant(left, use_llm=False).pk == review.pk
    left.refresh_from_db()
    assert left.product_id is None
    assert CatalogProduct.objects.count() == 1


def test_incomplete_identity_uses_no_provider_even_when_requested(make_variant, monkeypatch):
    variant = make_variant("left", omit=("registration",), iphone=True)
    monkeypatch.setattr(
        "matching.llm.requests.post", lambda *a, **k: pytest.fail("No provider calls")
    )
    review = match_variant(variant, use_llm=True, full_llm_analysis=True)
    assert review.evidence["matching_method"] == "deterministic"
    assert "registration" in review.evidence["missing"]
    assert not any(key.startswith("llm") for key in review.evidence)
    variant.refresh_from_db()
    assert "registration" not in variant.attributes
    assert variant.product_id is None and not CatalogProduct.objects.exists()


def test_complete_exact_match_uses_no_model_calls(make_variant, monkeypatch):
    initiating = make_variant("left")
    peer = make_variant("right")

    def unexpected(*args, **kwargs):
        pytest.fail("Deterministic exact matching does not require a model call.")

    for function in ("extract_identity_evidence", "suggest_identity_label_mappings", "adjudicate"):
        monkeypatch.setattr(f"matching.llm.{function}", unexpected)
    decision = match_variant(initiating)
    assert isinstance(decision, MatchDecision)
    peer.refresh_from_db()
    assert peer.product_id == decision.product_id
    later = make_variant("third")
    assert match_variant(later).product_id == decision.product_id
    assert CatalogProduct.objects.count() == 1


def test_legacy_full_analysis_flag_does_not_call_model_or_change_peer_evidence(
    make_variant, monkeypatch
):
    initiating = make_variant("left")
    peer = make_variant("right")
    monkeypatch.setattr(
        "matching.llm.extract_identity_evidence",
        lambda *a, **k: pytest.fail("Matching must not perform model analysis"),
    )
    decision = match_variant(initiating, use_llm=True, full_llm_analysis=True)
    assert isinstance(decision, MatchDecision)
    assert decision.evidence["matching_method"] == "deterministic"
    assert decision.evidence["source_evidence"]["variant_id"] == initiating.pk
    peer_decision = MatchDecision.objects.get(variant=peer)
    assert peer_decision.evidence["source_evidence"]["variant_id"] == peer.pk
    assert not any(key.startswith("llm") for key in peer_decision.evidence)
    assert CatalogProduct.objects.count() == 1


def test_complete_identity_without_snapshot_cannot_auto_merge(make_variant, monkeypatch):
    variant = make_variant("left")
    make_variant("right")
    monkeypatch.setattr(
        "matching.exact_catalog.evidence_snapshot_for_variant", lambda *_: {"status": "missing"}
    )
    assert match_variant(variant, use_llm=False).reason == "exact_source_evidence_missing"
    assert not CatalogProduct.objects.exists()


def test_audit_and_review_recheck_are_bounded_and_audit_is_read_only(make_variant):
    variant = make_variant("left")
    variant.status = "review"
    variant.save(update_fields=["status"])
    ReviewTask.objects.create(variant=variant, reason="exact_peer_required")
    make_variant("right")
    output = StringIO()
    call_command("audit_exact_catalog", stdout=output)
    data = json.loads(output.getvalue())
    assert data["complete_independent_groups"] == 1
    assert data["source_evidence_verified"] == 2
    assert not CatalogProduct.objects.exists()
    assert ReviewTask.objects.filter(status="pending").count() == 1
    result = match_pending_variants(limit=1, use_llm=False, include_reviewed=True)
    assert result == {"processed": 1, "selected": 1}
    assert CatalogProduct.objects.count() == 1
    assert MatchDecision.objects.count() == 2


def test_audit_preview_separates_ready_groups_from_blocked_or_out_of_scope_rows(make_variant):
    first = make_variant("left")
    second = make_variant("right")
    incomplete = make_variant("incomplete", omit=("sim_configuration",))
    make_variant("single", storage_gb=256)
    deferred = make_variant("left", sku="deferred", storage_gb=512)
    ReviewTask.objects.create(variant=deferred, reason="exact_peer_required", status="deferred")
    make_variant("right", sku="another", storage_gb=512)

    output = StringIO()
    call_command("audit_exact_catalog", stdout=output)
    data = json.loads(output.getvalue())
    preview = data["matching_preview"]
    assert data["scope"]["all_current_in_scope_scanned"] is True
    assert data["by_category"]["phone"]["scanned"] == 6
    assert data["by_source"]["left"]["complete_identity"] == 2
    assert data["missing_or_invalid_fields"]["phone.sim_configuration"] == 1
    assert preview["variants_by_outcome"] == {
        "would_create": 4,
        "deferred_preserved": 1,
        "exact_identity_incomplete": 1,
    }
    assert preview["groups_by_outcome"] == {"would_create": 3}
    assert preview["candidate_group_examples"][0]["variant_ids"] == [first.pk, second.pk]
    assert any(row["variant_id"] == incomplete.pk for row in preview["blocked_variant_examples"])
    assert not CatalogProduct.objects.exists()
    assert not MatchDecision.objects.exists()
    assert ReviewTask.objects.filter(status="deferred").count() == 1

    limited = StringIO()
    call_command("audit_exact_catalog", limit=1, example_limit=0, stdout=limited)
    data = json.loads(limited.getvalue())
    assert data["scope"]["all_current_in_scope_scanned"] is False
    assert data["matching_preview"]["variants_by_outcome"] == {"would_create": 1}
    assert data["matching_preview"]["candidate_group_examples"] == []


def test_audit_preview_distinguishes_existing_catalog_from_legacy_color_candidate(make_variant):
    left = make_variant("left")
    make_variant("right")
    product = match_variant(left, use_llm=False).product
    unlinked = make_variant("another")
    clothing = make_variant("left", category="clothing", sku="shirt", colorway="black")
    legacy_attrs = {**clothing.attributes, "colorway": "black"}
    legacy = CatalogProduct.objects.create(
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
    assert CatalogProduct.objects.count() == 2
    assert MatchDecision.objects.count() == 2


def test_batch_finishes_without_any_model_calls(make_variant, monkeypatch):
    make_variant("left", omit=("registration",), iphone=True)
    make_variant("right", omit=("registration",), iphone=True)
    monkeypatch.setattr(
        "matching.llm.requests.post", lambda *a, **k: pytest.fail("No provider calls")
    )
    assert match_pending_variants(limit=2, use_llm=True) == {"processed": 2, "selected": 2}
    assert ReviewTask.objects.filter(reason="exact_identity_incomplete").count() == 2
    assert not CatalogProduct.objects.exists()


def test_adaptive_backlog_can_resume_after_variant_id(make_variant):
    first = make_variant("left", omit=("registration",), iphone=True)
    second = make_variant("right", omit=("registration",), iphone=True)
    match_variant(first, use_llm=False)
    match_variant(second, use_llm=False)
    report = match_pending_variants(
        limit=1, use_llm=False, include_reviewed=True, after_id=first.pk
    )
    assert report == {"processed": 1, "selected": 1, "last_variant_id": second.pk}
    assert match_pending_variants(
        limit=1, use_llm=False, include_reviewed=True, after_id=second.pk
    ) == {"processed": 0, "selected": 0, "last_variant_id": second.pk}


def test_backlog_reports_deterministic_cursor_even_if_legacy_flag_enabled(
    make_variant, monkeypatch
):
    first = make_variant("left", omit=("registration",), iphone=True)
    second = make_variant("right", omit=("registration",), iphone=True)

    monkeypatch.setattr(
        "matching.llm.requests.post", lambda *a, **k: pytest.fail("No provider calls")
    )
    report = match_pending_variants(limit=2, include_reviewed=True, after_id=0, use_llm=True)
    assert report == {
        "processed": 2,
        "selected": 2,
        "last_variant_id": second.pk,
    }
    assert ReviewTask.objects.filter(variant=first, status="pending").exists()
