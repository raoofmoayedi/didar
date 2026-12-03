"""Behavioral tests: conflict barriers, routing, undo, races and actual training."""

import json
from itertools import count
from unittest.mock import Mock

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError

from catalog.models import (
    AIResult,
    CatalogProduct,
    Category,
    MatchDecision,
    MatchLabel,
    RetailerProductPage,
    RetailerVariant,
    ReviewTask,
    Source,
    Store,
)
from catalog.profiles import identity_key
from matching.features import hard_conflicts
from matching.llm import AdjudicationUnavailable, adjudicate, validate_result
from matching.ml import (
    evaluate_model,
    group_rows,
    load_dataset,
    load_model,
    score_pairs,
    synthetic_dataset,
    train_model,
)
from matching.services import (
    approve_match,
    create_product_from_variant,
    match_variant,
    merge_products,
    reject_match,
    undo_decision,
)


def llm_response(body, *, status=200):
    response = Mock(status_code=status)
    response.iter_content.return_value = [json.dumps(body).encode()]
    return response


@pytest.fixture
def factory(db):
    serial = count(1)
    examples = {
        row["left"]["category"]: row["left"]["attributes"] for row in synthetic_dataset(families=10)
    }
    store = Store.objects.create(name="Demo store", slug="matching-demo", is_demo=True)
    source = Source.objects.create(store=store, key="matching-demo", adapter="import")

    def create(
        *,
        category="phone",
        attributes=None,
        model="X100",
        brand="Example",
        product=False,
        legacy=False,
    ):
        number = next(serial)
        category_obj, _ = Category.objects.get_or_create(slug=category, defaults={"name": category})
        attrs = {**examples[category], **(attributes or {})}
        values = dict(
            category=category_obj,
            title=f"{brand} {model}",
            brand=brand,
            model=model,
            attributes=attrs,
        )
        if product:
            return CatalogProduct.objects.create(
                **values,
                identity_key=f"legacy-{number}"
                if legacy
                else identity_key(category, brand, model, attrs),
                is_demo=True,
            )
        page = RetailerProductPage.objects.create(
            source=source, external_id=str(number), url=f"https://example.com/{number}"
        )
        return RetailerVariant.objects.create(
            **values, page=page, external_id=str(number), identity_hash=f"revision-{number}"
        )

    return create


@pytest.fixture
def staff(db):
    return get_user_model().objects.create_user(username="matcher-staff", is_staff=True)


@pytest.mark.django_db
def test_human_approval_resolves_review_and_preserves_offer_identity(factory, staff):
    product = factory(product=True)
    variant = factory(attributes={"color": "red", "condition": "used", "warranty": "one year"})
    ReviewTask.objects.create(variant=variant, reason="uncertain")
    decision = approve_match(variant, product, actor=staff, reason="reviewed")
    variant.refresh_from_db()
    assert variant.product == product and variant.human_verified
    assert variant.reviews.get().status == "resolved"
    assert decision.method == "human" and MatchLabel.objects.get().label == "same"
    assert decision.previous_product_id is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "category",
    [
        "phone",
        "television",
        "laptop",
        "tablet",
        "monitor",
        "audio",
        "watch",
        "console",
        "camera",
        "network",
    ],
)
def test_all_categories_reject_package_conflicts(factory, category):
    variant = factory(category=category, attributes={"package": "standard"})
    product = factory(category=category, attributes={"package": "bundle"}, product=True)
    assert "package" in hard_conflicts(variant, product)
    with pytest.raises(ValidationError):
        approve_match(variant, product)


@pytest.mark.django_db
@pytest.mark.parametrize("difference", [{"ram_gb": 12}, {"storage_gb": 512}])
def test_phone_capacity_conflicts_cannot_be_overridden(factory, difference):
    variant = factory(attributes={"ram_gb": 8, "storage_gb": 256})
    product = factory(attributes={"ram_gb": 8, "storage_gb": 256, **difference}, product=True)
    with pytest.raises(ValidationError):
        approve_match(variant, product)
    variant.refresh_from_db()
    assert variant.product_id is None and not MatchDecision.objects.exists()


@pytest.mark.django_db
def test_category_brand_model_conflicts_block(factory):
    variant = factory()
    for product in [
        factory(product=True, brand="Other"),
        factory(product=True, model="X101"),
        factory(product=True, category="tablet"),
    ]:
        with pytest.raises(ValidationError):
            approve_match(variant, product)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "fields", [{"brand": "unknown"}, {"model": "نامشخص"}, {"brand": ""}, {"model": ""}]
)
def test_unknown_brand_or_model_never_creates_or_matches(factory, fields):
    variant = factory(**fields)
    assert match_variant(variant).reason == "missing_identity"
    with pytest.raises(ValidationError):
        create_product_from_variant(variant)


@pytest.mark.django_db
def test_brand_aliases_and_normalized_models_share_identity_and_family(factory, staff):
    persian = factory(brand="سامسونگ", model=" Galaxy   S24 ")
    english = factory(brand="SAMSUNG", model="galaxy s24")
    first = create_product_from_variant(persian, actor=staff)
    second = create_product_from_variant(english, actor=staff)
    assert first.pk == second.pk and first.brand == "samsung"
    assert first.family.brand == "samsung" and first.family.model == "galaxy s24"


@pytest.mark.django_db
def test_missing_identity_is_review_never_wildcard(factory, monkeypatch):
    variant = factory(attributes={"storage_gb": ""})
    factory(product=True)
    monkeypatch.setattr(
        "matching.services.load_model", Mock(side_effect=AssertionError("must stop before ML"))
    )
    result = match_variant(variant)
    assert isinstance(result, ReviewTask) and result.reason == "missing_identity"
    with pytest.raises(ValidationError):
        create_product_from_variant(variant)


@pytest.mark.django_db
def test_unknown_canonical_or_member_cannot_bridge_clusters(factory):
    unknown_product = factory(product=True, attributes={"storage_gb": ""})
    known = factory(attributes={"storage_gb": 256})
    with pytest.raises(ValidationError):
        approve_match(known, unknown_product)
    product = factory(product=True, attributes={"storage_gb": 256})
    unknown_member = factory(attributes={"storage_gb": ""})
    RetailerVariant.objects.filter(pk=unknown_member.pk).update(product=product)
    with pytest.raises(ValidationError):
        approve_match(known, product)


@pytest.mark.django_db
def test_optional_unknown_identity_cannot_bridge_two_known_conflicts(factory):
    canonical = factory(product=True, attributes={"ram_gb": ""})
    first = factory(attributes={"ram_gb": 8})
    approve_match(first, canonical)
    conflicting = factory(attributes={"ram_gb": 12})
    # Both individually agree with every known canonical field, but not each other.
    assert not hard_conflicts(conflicting, canonical)
    with pytest.raises(ValidationError):
        approve_match(conflicting, canonical)
    conflicting.refresh_from_db()
    assert conflicting.product_id is None
    routed = match_variant(conflicting)
    assert isinstance(routed, ReviewTask) and routed.reason == "hard_conflict"
    assert routed.evidence["blocked_candidates"][0]["conflicts"] == ["cluster_identity"]


@pytest.mark.django_db
def test_merge_checks_member_pairs_when_both_canonical_fields_are_unknown(factory):
    source = factory(product=True, attributes={"ram_gb": ""})
    target = factory(product=True, attributes={"ram_gb": ""}, legacy=True)
    first, second = factory(attributes={"ram_gb": 8}), factory(attributes={"ram_gb": 12})
    approve_match(first, source)
    approve_match(second, target)
    with pytest.raises(ValidationError):
        merge_products(source, target)
    source.refresh_from_db()
    first.refresh_from_db()
    assert source.is_active and first.product_id == source.pk


@pytest.mark.django_db
def test_hard_conflict_stops_even_perfect_ml_and_llm(factory, monkeypatch):
    variant = factory(attributes={"storage_gb": 256})
    factory(product=True, attributes={"storage_gb": 512})
    monkeypatch.setattr(
        "matching.services.load_model", Mock(side_effect=AssertionError("must not score"))
    )
    monkeypatch.setattr(
        "matching.llm.adjudicate", Mock(side_effect=AssertionError("must not ask LLM"))
    )
    result = match_variant(variant)
    assert result.reason == "hard_conflict"
    assert "storage_gb" in result.evidence["blocked_candidates"][0]["conflicts"]


@pytest.mark.django_db
def test_high_confidence_ml_matches_complete_identity(factory, monkeypatch):
    variant, product = factory(), factory(product=True)
    monkeypatch.setattr(
        "matching.services.load_model", lambda: {"version": "test-real", "dataset_kind": "labeled"}
    )
    monkeypatch.setattr("matching.services.score_pairs", lambda artifact, pairs: [0.999])
    result = match_variant(variant)
    assert (
        result.product == product and result.method == "ml" and result.model_version == "test-real"
    )
    assert not MatchLabel.objects.exists()


@pytest.mark.django_db
def test_synthetic_model_cannot_approve_live_data(factory, monkeypatch, settings):
    variant = factory()
    product = factory(product=True)
    product.is_demo = False
    product.save(update_fields=["is_demo"])
    variant.page.source.store.is_demo = False
    variant.page.source.store.save(update_fields=["is_demo"])
    settings.LLM_API_KEY = ""
    monkeypatch.setattr(
        "matching.services.load_model", lambda: {"version": "demo", "dataset_kind": "synthetic"}
    )
    monkeypatch.setattr("matching.services.score_pairs", lambda artifact, pairs: [0.999])
    result = match_variant(variant)
    assert isinstance(result, ReviewTask)
    from catalog.comparison_identity import NON_IPHONE_PHONE_COMPARISON_CONTRACT

    assert result.evidence["policy"] == NON_IPHONE_PHONE_COMPARISON_CONTRACT
    assert result.reason in {"exact_identity_incomplete", "exact_source_evidence_missing"}
    variant.refresh_from_db()
    assert variant.product_id is None


@pytest.mark.django_db
def test_missing_credentials_queues_review_without_network(factory, monkeypatch, settings):
    variant, product = factory(), factory(product=True)
    settings.LLM_API_KEY = ""
    monkeypatch.setattr("matching.services.load_model", lambda: None)
    monkeypatch.setattr(
        "matching.llm.requests.post", Mock(side_effect=AssertionError("network not permitted"))
    )
    result = match_variant(variant)
    assert result.reason == "deterministic_review_required" and result.suggested_product == product
    assert match_variant(variant).pk == result.pk


@pytest.mark.django_db
def test_uncertain_demo_model_queues_review_regardless_of_legacy_llm_flag(factory, monkeypatch):
    variant = factory()
    factory(product=True)
    monkeypatch.setattr(
        "matching.services.load_model", lambda: {"version": "low", "dataset_kind": "labeled"}
    )
    monkeypatch.setattr("matching.services.score_pairs", lambda artifact, pairs: [0.6])
    monkeypatch.setattr(
        "matching.llm.adjudicate",
        Mock(side_effect=AssertionError("Must not call a model")),
    )
    assert match_variant(variant, use_llm=True).reason == "deterministic_review_required"
    assert match_variant(variant, use_llm=False).reason == "deterministic_review_required"


@pytest.mark.django_db
def test_explicit_model_diagnostic_is_cached_and_cannot_drive_matching(
    factory, monkeypatch, settings
):
    variant, product = factory(), factory(product=True)
    settings.LLM_API_KEY, settings.LLM_MODEL = "test-only", "test-model"
    settings.LLM_AUTO_MATCH_ENABLED = False
    result = {
        "decision": "match",
        "candidate_id": product.pk,
        "confidence": 0.99,
        "evidence": ["All supplied identity attributes agree."],
    }
    response = llm_response(
        {
            "choices": [{"message": {"content": json.dumps(result)}}],
            "usage": {"total_tokens": 55},
        }
    )
    post = Mock(return_value=response)
    monkeypatch.setattr("matching.llm.requests.post", post)
    monkeypatch.setattr("matching.services.load_model", lambda: None)
    adjudicate(variant, [product])
    adjudicate(variant, [product])
    decision = match_variant(variant)
    assert isinstance(decision, ReviewTask) and decision.reason == "deterministic_review_required"
    assert decision.suggested_product == product and post.call_count == 1
    assert AIResult.objects.get().tokens == 55


@pytest.mark.django_db
def test_legacy_llm_opt_in_cannot_enable_model_memberships(factory, monkeypatch, settings):
    settings.LLM_AUTO_MATCH_ENABLED = True
    variant = factory()
    factory(product=True)
    monkeypatch.setattr("matching.services.load_model", lambda: None)
    monkeypatch.setattr(
        "matching.llm.adjudicate",
        Mock(side_effect=AssertionError("Matching does not call LLMs")),
    )
    result = match_variant(variant, use_llm=True, full_llm_analysis=True)
    assert isinstance(result, ReviewTask) and result.reason == "deterministic_review_required"
    variant.refresh_from_db()
    assert variant.product_id is None
    # Compatible incomplete optional identity does not satisfy exact identity.
    partial = factory(attributes={"ram_gb": ""})
    assert isinstance(match_variant(partial), ReviewTask)


@pytest.mark.django_db
def test_matching_task_can_be_scoped_to_ingested_ids(factory, monkeypatch):
    from matching.tasks import match_pending_variants

    first, unrelated = factory(), factory()
    matcher = Mock()
    monkeypatch.setattr("matching.services.match_variant", matcher)
    result = match_pending_variants(variant_ids=[first.pk], limit=10, use_llm=False)
    assert result == {"processed": 1, "selected": 1}
    assert matcher.call_args.args[0].pk == first.pk
    assert unrelated.pk != first.pk


@pytest.mark.parametrize(
    "invalid",
    [
        {"decision": "match", "candidate_id": 999, "confidence": 0.99, "evidence": ["x"]},
        {"decision": "match", "candidate_id": 1, "confidence": "0.99", "evidence": ["x"]},
        {"decision": "match", "candidate_id": 1, "confidence": float("nan"), "evidence": ["x"]},
        {"decision": "match", "candidate_id": 1, "confidence": 0.99, "evidence": []},
        {"decision": "match", "candidate_id": True, "confidence": 0.99, "evidence": ["x"]},
        {"decision": "match", "candidate_id": None, "confidence": 0.99, "evidence": ["x"]},
    ],
)
def test_llm_schema_rejects_invalid_outputs(invalid):
    with pytest.raises(ValueError):
        validate_result(invalid, [1])


@pytest.mark.django_db
def test_explicit_llm_bad_schema_records_failure_without_changing_matching(
    factory, monkeypatch, settings
):
    variant = factory()
    product = factory(product=True)
    settings.LLM_API_KEY, settings.LLM_MODEL = "test-only", "test-model"
    response = llm_response({"choices": [{"message": {"content": '{"approve":true}'}}]})
    monkeypatch.setattr("matching.llm.requests.post", Mock(return_value=response))
    monkeypatch.setattr("matching.services.load_model", lambda: None)
    with pytest.raises(AdjudicationUnavailable, match="llm_provider_error_or_invalid_schema"):
        adjudicate(variant, [product])
    assert AIResult.objects.get().status == "invalid"
    assert match_variant(variant).reason == "deterministic_review_required"


@pytest.mark.django_db
def test_human_override_survives_later_automation_and_race(factory, staff, monkeypatch):
    variant, product = factory(), factory(product=True)
    decision = reject_match(variant, product, actor=staff)
    monkeypatch.setattr(
        "matching.services.load_model", Mock(side_effect=AssertionError("human decision is final"))
    )
    assert match_variant(variant).pk == decision.pk
    other = factory()
    monkeypatch.setattr(
        "matching.services.load_model", lambda: {"version": "real", "dataset_kind": "labeled"}
    )

    def human_wins(artifact, pairs):
        approve_match(other, product, actor=staff)
        return [0.999]

    monkeypatch.setattr("matching.services.score_pairs", human_wins)
    result = match_variant(other)
    assert result.method == "human" and result.actor == staff


@pytest.mark.django_db
def test_create_uses_identity_and_family_color_does_not_split(factory, staff):
    first, second = factory(attributes={"color": "black"}), factory(attributes={"color": "red"})
    a = create_product_from_variant(first, actor=staff)
    b = create_product_from_variant(second, actor=staff)
    assert a.pk == b.pk and a.family_id
    assert "color" not in a.attributes
    upgraded = factory(attributes={"storage_gb": 512})
    c = create_product_from_variant(upgraded, actor=staff)
    assert c.pk != a.pk and c.family_id == a.family_id


@pytest.mark.django_db
def test_undo_restores_membership_preserves_history_and_deactivates_label(factory, staff):
    variant, product = factory(), factory(product=True)
    decision = approve_match(variant, product, actor=staff)
    undo = undo_decision(decision, actor=staff)
    variant.refresh_from_db()
    decision.refresh_from_db()
    assert variant.product_id is None and not variant.human_verified
    assert decision.product_id == product.pk and decision.reverted_at
    assert undo.decision == "undo" and undo.previous_product_id == product.pk
    assert not MatchLabel.objects.get().is_active
    assert variant.reviews.filter(status="pending").exists()
    with pytest.raises(ValidationError):
        undo_decision(decision, actor=staff)


@pytest.mark.django_db
def test_undo_rejects_newer_decisions_or_changed_state(factory):
    variant, product = factory(), factory(product=True)
    first = approve_match(variant, product)
    reject_match(variant, product)
    with pytest.raises(ValidationError):
        undo_decision(first)
    other = factory()
    decision = approve_match(other, product)
    RetailerVariant.objects.filter(pk=other.pk).update(status="changed")
    with pytest.raises(ValidationError):
        undo_decision(decision)


@pytest.mark.django_db
def test_merge_conflict_is_atomic_and_valid_merge_undo_keeps_fk_history(factory, staff):
    source, target = factory(product=True), factory(product=True, legacy=True)
    variant = factory()
    prior = approve_match(variant, source, actor=staff)
    incompatible = factory(attributes={"storage_gb": 512})
    RetailerVariant.objects.filter(pk=incompatible.pk).update(product=source)
    with pytest.raises(ValidationError):
        merge_products(source, target, actor=staff)
    variant.refresh_from_db()
    source.refresh_from_db()
    assert variant.product_id == source.pk and source.is_active
    RetailerVariant.objects.filter(pk=incompatible.pk).update(product=None)
    records = merge_products(source, target, actor=staff)
    variant.refresh_from_db()
    prior.refresh_from_db()
    source.refresh_from_db()
    assert (
        variant.product_id == target.pk and prior.product_id == source.pk and not source.is_active
    )
    undo_decision(records[0], actor=staff)
    source.refresh_from_db()
    variant.refresh_from_db()
    assert source.is_active and variant.product_id == source.pk and variant.human_verified


def test_real_training_calibration_persistence_and_disjoint_holdout(tmp_path):
    rows = synthetic_dataset(families=40)
    path = tmp_path / "matcher.joblib"
    artifact = train_model(rows, path, dataset_kind="synthetic")
    assert path.exists()
    splits = artifact["split_families"]
    assert not (set(splits["train"]) & set(splits["calibration"]))
    assert not (set(splits["train"]) & set(splits["test"]))
    assert not (set(splits["calibration"]) & set(splits["test"]))
    assert artifact["metrics"]["synthetic_warning"]
    loaded = load_model(path)
    scores = score_pairs(
        loaded, [(rows[0]["left"], rows[0]["right"]), (rows[1]["left"], rows[1]["right"])]
    )
    assert scores[0] > scores[1] and all(0 <= value <= 1 for value in scores)
    metrics = evaluate_model(loaded)
    assert metrics["rows"] == artifact["metrics"]["test_rows"]
    with pytest.raises(ValueError, match="training/calibration"):
        evaluate_model(loaded, rows)


def test_grouping_links_shared_family_even_with_different_declared_groups():
    rows = synthetic_dataset(families=10)
    first, second = rows[0], dict(rows[0], group="deliberately-different")
    assert group_rows([first, second])[0] == group_rows([first, second])[1]


def test_training_requires_independent_families_and_accepts_export(tmp_path):
    rows = synthetic_dataset(families=2)
    export = tmp_path / "labels.jsonl"
    export.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    assert load_dataset(export) == rows
    with pytest.raises(ValueError, match="six independent"):
        train_model(rows, tmp_path / "too-small.joblib")


@pytest.mark.django_db
def test_automation_detects_human_approve_then_undo_aba_race(factory, staff, monkeypatch):
    variant, product = factory(), factory(product=True)
    monkeypatch.setattr(
        "matching.services.load_model", lambda: {"version": "test", "dataset_kind": "labeled"}
    )

    def changed_and_restored(artifact, pairs):
        human = approve_match(variant, product, actor=staff)
        undo_decision(human, actor=staff)
        return [0.999]

    monkeypatch.setattr("matching.services.score_pairs", changed_and_restored)
    with pytest.raises(ValidationError):
        match_variant(variant)
    variant.refresh_from_db()
    assert variant.product_id is None and variant.decisions.latest("pk").decision == "undo"
    assert variant.reviews.filter(status="pending").exists()


@pytest.mark.django_db
def test_merge_undo_cannot_resurrect_a_source_after_a_newer_merge(factory):
    source, target, later_target = (
        factory(product=True),
        factory(product=True, legacy=True),
        factory(product=True, legacy=True),
    )
    first, second = factory(), factory()
    approve_match(first, source)
    approve_match(second, source)
    initial = merge_products(source, target)
    undo_decision(next(record for record in initial if record.variant_id == first.pk))
    merge_products(source, later_target)
    with pytest.raises(ValidationError, match="newer merge"):
        undo_decision(next(record for record in initial if record.variant_id == second.pk))
    source.refresh_from_db()
    second.refresh_from_db()
    assert not source.is_active and second.product_id == target.pk


@pytest.mark.django_db
def test_undo_restores_the_previously_active_training_label(factory):
    variant, product = factory(), factory(product=True)
    approved = approve_match(variant, product)
    rejected = reject_match(variant, product)
    undo_decision(rejected)
    active = MatchLabel.objects.get(is_active=True)
    assert active.decision_id == approved.pk and active.label == "same"


@pytest.mark.django_db
def test_missing_optional_input_does_not_hide_corrupt_existing_cluster(factory):
    product = factory(product=True, attributes={"ram_gb": ""})
    first, second = factory(attributes={"ram_gb": 8}), factory(attributes={"ram_gb": 12})
    RetailerVariant.objects.filter(pk__in=[first.pk, second.pk]).update(product=product)
    incoming = factory(attributes={"ram_gb": ""})
    with pytest.raises(ValidationError):
        approve_match(incoming, product)
    assert match_variant(incoming).reason == "hard_conflict"


@pytest.mark.django_db
def test_family_key_is_unambiguous_when_merchant_identifiers_contain_delimiters(factory):
    first = create_product_from_variant(factory(brand="a|b", model="c"))
    second = create_product_from_variant(factory(brand="a", model="b|c"))
    assert first.family_id != second.family_id


@pytest.mark.django_db
def test_untracked_empty_merge_is_rejected(factory):
    source, target = factory(product=True), factory(product=True, legacy=True)
    with pytest.raises(ValidationError, match="without current members"):
        merge_products(source, target)
    source.refresh_from_db()
    assert source.is_active and not MatchDecision.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("probabilities", [[], [float("nan")], [-0.1], [1.1]])
def test_invalid_model_probabilities_fall_back_to_review(
    factory, monkeypatch, settings, probabilities
):
    variant = factory()
    factory(product=True)
    settings.LLM_API_KEY = ""
    monkeypatch.setattr(
        "matching.services.load_model", lambda: {"version": "bad", "dataset_kind": "labeled"}
    )
    monkeypatch.setattr("matching.services.score_pairs", lambda *args: probabilities)
    result = match_variant(variant)
    assert (
        isinstance(result, ReviewTask) and result.evidence["model_error"] == "artifact_unavailable"
    )


@pytest.mark.django_db
def test_model_inference_failure_falls_back_instead_of_aborting(factory, monkeypatch, settings):
    variant = factory()
    factory(product=True)
    settings.LLM_API_KEY = ""
    monkeypatch.setattr(
        "matching.services.load_model", lambda: {"version": "bad", "dataset_kind": "labeled"}
    )
    monkeypatch.setattr("matching.services.score_pairs", Mock(side_effect=KeyError("broken model")))
    assert isinstance(match_variant(variant), ReviewTask)


@pytest.mark.parametrize("artifact", [[], {}, {"schema_version": 2, "feature_names": []}])
def test_malformed_persisted_artifacts_are_rejected(tmp_path, artifact):
    import joblib

    path = tmp_path / "malformed.joblib"
    joblib.dump(artifact, path)
    with pytest.raises(ValueError, match="incompatible"):
        load_model(path)


@pytest.mark.django_db
def test_corrupt_pickle_stack_routes_to_review_and_controlled_evaluation_error(
    factory, settings, tmp_path
):
    from django.core.management import call_command
    from django.core.management.base import CommandError

    settings.MODEL_PATH = tmp_path / "broken.joblib"
    settings.MODEL_PATH.write_bytes(b"0.")
    variant = factory()
    factory(product=True)
    result = match_variant(variant, use_llm=False)
    assert isinstance(result, ReviewTask)
    assert result.evidence["model_error"] == "artifact_unavailable"
    variant.refresh_from_db()
    assert variant.product_id is None
    assert not MatchDecision.objects.exists()
    with pytest.raises(CommandError):
        call_command("evaluate_matcher", model=str(settings.MODEL_PATH))
    assert settings.MODEL_PATH.read_bytes() == b"0."


def test_model_must_be_retrained_after_normalization_policy_changes(tmp_path, monkeypatch):
    path = tmp_path / "model.joblib"
    train_model(synthetic_dataset(families=20), path)
    assert load_model(path)
    monkeypatch.setattr("matching.ml.policy_fingerprint", lambda: "changed-normalizer")
    with pytest.raises(ValueError, match="retrain"):
        load_model(path)


@pytest.mark.parametrize(
    "change",
    [
        {"category": []},
        {"attributes": []},
        {"brand": None},
    ],
)
def test_invalid_labeled_entities_fail_before_artifact_creation(tmp_path, change):
    rows = synthetic_dataset(families=10)
    rows[0] = {**rows[0], "left": {**rows[0]["left"], **change}}
    path = tmp_path / "should-not-exist.joblib"
    with pytest.raises(ValueError):
        train_model(rows, path)
    assert not path.exists()


def test_positive_labels_cannot_contradict_the_hard_identity_policy(tmp_path):
    rows = synthetic_dataset(families=10)
    rows[1]["label"] = 1
    with pytest.raises(ValueError, match="positive label"):
        train_model(rows, tmp_path / "invalid.joblib")


def test_zero_is_a_real_declared_group_identifier():
    rows = synthetic_dataset(families=2)
    first, second = {**rows[0], "group": 0}, {**rows[6], "group": 0}
    assert group_rows([first, second])[0] == group_rows([first, second])[1]


@pytest.mark.django_db
def test_exact_canonical_candidate_survives_noisy_retrieval(factory):
    from matching.features import retrieve_candidates

    variant = factory()
    correct = factory(product=True)
    correct.title = "Different translated store headline"
    correct.save(update_fields=["title"])
    for index in range(30):
        factory(product=True, attributes={"ram_gb": 12, "region": f"region-{index}"})
    assert retrieve_candidates(variant)[0].pk == correct.pk


@pytest.mark.django_db
@pytest.mark.parametrize(
    "usage", [None, "malformed", {"total_tokens": 10**100}, {"total_tokens": -1}]
)
def test_malformed_llm_usage_does_not_crash_explicit_diagnostic(
    factory, monkeypatch, settings, usage
):
    variant, product = factory(), factory(product=True)
    settings.LLM_API_KEY, settings.LLM_MODEL = "test", "test"
    settings.LLM_AUTO_MATCH_ENABLED = False
    result = {
        "decision": "match",
        "candidate_id": product.pk,
        "confidence": 0.99,
        "evidence": ["Same provided identity"],
    }
    response = llm_response(
        {"choices": [{"message": {"content": json.dumps(result)}}], "usage": usage}
    )
    post = Mock(return_value=response)
    monkeypatch.setattr("matching.llm.requests.post", post)
    monkeypatch.setattr("matching.services.load_model", lambda: None)
    parsed, _ = adjudicate(variant, [product])
    assert parsed["decision"] == "match"
    assert AIResult.objects.get().tokens == 0
    assert post.call_args.kwargs["stream"] and not post.call_args.kwargs["allow_redirects"]
    response.close.assert_called_once()


@pytest.mark.django_db
@pytest.mark.parametrize("malformed", ["duplicate", "huge_confidence", "oversized", "redirect"])
def test_adversarial_llm_output_is_bounded_in_explicit_diagnostic(
    factory, monkeypatch, settings, malformed
):
    variant, product = factory(), factory(product=True)
    settings.LLM_API_KEY, settings.LLM_MODEL = "test", "test"
    content = '{"decision":"match","decision":"unsure","candidate_id":null,"confidence":1,"evidence":["x"]}'
    if malformed == "huge_confidence":
        content = json.dumps(
            {
                "decision": "match",
                "candidate_id": product.pk,
                "confidence": 10**1000,
                "evidence": ["x"],
            }
        )
    response = llm_response(
        {"choices": [{"message": {"content": content}}]},
        status=302 if malformed == "redirect" else 200,
    )
    if malformed == "oversized":
        response.iter_content.return_value = [b"x" * 600000, b"x" * 600000]
    monkeypatch.setattr("matching.llm.requests.post", Mock(return_value=response))
    monkeypatch.setattr("matching.services.load_model", lambda: None)
    with pytest.raises(AdjudicationUnavailable, match="llm_provider_error_or_invalid_schema"):
        adjudicate(variant, [product])
    assert AIResult.objects.get().status == "invalid"
    response.close.assert_called_once()


@pytest.mark.django_db
def test_concurrent_llm_failure_does_not_replace_a_valid_cache(factory, monkeypatch, settings):
    from matching.llm import AdjudicationUnavailable

    variant, product = factory(), factory(product=True)
    settings.LLM_API_KEY, settings.LLM_MODEL = "test", "test"
    result = {
        "decision": "match",
        "candidate_id": product.pk,
        "confidence": 0.99,
        "evidence": ["identity"],
    }
    monkeypatch.setattr(
        "matching.llm.requests.post",
        Mock(
            return_value=llm_response({"choices": [{"message": {"content": json.dumps(result)}}]})
        ),
    )
    adjudicate(variant, [product])
    cached = AIResult.objects.get()
    AIResult.objects.filter(pk=cached.pk).update(status="invalid")

    def other_request_finished(*args, **kwargs):
        AIResult.objects.filter(pk=cached.pk).update(status="valid", result=result)
        return llm_response({"choices": []})

    monkeypatch.setattr("matching.llm.requests.post", other_request_finished)
    with pytest.raises(AdjudicationUnavailable):
        adjudicate(variant, [product])
    cached.refresh_from_db()
    assert cached.status == "valid" and cached.result == result


@pytest.mark.django_db
def test_unknown_database_label_is_not_silently_a_negative(factory, tmp_path):
    from django.core.management import call_command
    from django.core.management.base import CommandError

    variant, product = factory(), factory(product=True)
    MatchLabel.objects.create(variant=variant, product=product, label="unsure")
    with pytest.raises(CommandError, match="unknown labels"):
        call_command(
            "train_matcher", database_labels=True, output=str(tmp_path / "never-written.joblib")
        )
    assert not (tmp_path / "never-written.joblib").exists()


@pytest.mark.django_db
@pytest.mark.parametrize("invalid_model", ["   ", "x" * 101])
def test_invalid_llm_model_configuration_does_not_affect_matching(
    factory, monkeypatch, settings, invalid_model
):
    variant = factory()
    product = factory(product=True)
    settings.LLM_API_KEY, settings.LLM_MODEL = "test", invalid_model
    monkeypatch.setattr("matching.services.load_model", lambda: None)
    monkeypatch.setattr(
        "matching.llm.requests.post",
        Mock(side_effect=AssertionError("invalid config must not call network")),
    )
    with pytest.raises(AdjudicationUnavailable, match="llm_model_invalid"):
        adjudicate(variant, [product])
    assert match_variant(variant, use_llm=True).reason == "deterministic_review_required"
