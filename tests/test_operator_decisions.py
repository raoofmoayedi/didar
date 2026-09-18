"""Operator decisions retain evidence without converting uncertainty into labels."""

from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import OperationalError
from django.urls import reverse

from catalog.demo import demo_record
from catalog.models import (
    BaseProduct,
    Category,
    MatchDecision,
    MatchLabel,
    PageSnapshot,
    PriceObservation,
    ReviewTask,
    Source,
    Store,
)
from catalog.profiles import identity_key
from ingestion.services import ingest_record
from matching.review import (
    decision_token,
    product_token,
    review_token,
    submit_review,
    undo_operator_decision,
)
from matching.services import match_variant


@pytest.fixture
def case(db, settings):
    settings.CATALOG_DEMO_ENABLED = True
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(slug="aria", name="Synthetic review fixture", is_demo=True)
    source = Source.objects.create(
        store=store, key="aria", base_url="https://aria.example", adapter="inline"
    )
    variant = ingest_record(source, demo_record(0, "aria"))[0]
    product = BaseProduct.objects.create(
        category=category,
        title=variant.title,
        brand=variant.brand,
        model=variant.model,
        attributes=variant.attributes,
        identity_key=identity_key("phone", variant.brand, variant.model, variant.attributes),
        is_demo=True,
    )
    task = ReviewTask.objects.create(variant=variant, reason="uncertain", evidence={"test": True})
    actor = get_user_model().objects.create_user(username="reviewer", is_staff=True)
    return SimpleNamespace(source=source, variant=variant, product=product, task=task, actor=actor)


def submit(case, action="approve", **overrides):
    # Each submission without an explicit old token represents a newly loaded form.
    case.task.refresh_from_db()
    if case.product.pk:
        case.product.refresh_from_db()
    values = {
        "action": action,
        "actor": case.actor,
        "reason": "مشخصات هویتی با شاهد ثبت‌شده بررسی شد",
        "evidence_reference": "تصویر و جدول مشخصات در شاهد ذخیره‌شده",
        "token": review_token(case.task),
        "product_id": case.product.pk,
        "candidate_token": product_token(case.product) if case.product.pk else None,
    }
    values.update(overrides)
    return submit_review(case.task.pk, **values)


@pytest.mark.parametrize("action,label", [("approve", "same"), ("reject", "different")])
def test_operator_decision_records_reason_source_and_label(case, action, label):
    decision = submit(case, action)
    case.task.refresh_from_db()
    evidence = decision.evidence["operator_review"]
    assert decision.actor == case.actor and decision.reason.startswith("مشخصات")
    assert decision.score is None
    assert evidence["task_id"] == case.task.pk
    assert evidence["source"]["identity_hash"] == case.variant.identity_hash
    assert evidence["source"]["revision"] == case.variant.revision
    assert evidence["review_evidence"] == {"test": True}
    assert evidence["evidence_reference"].startswith("تصویر")
    assert case.task.status == "resolved"
    assert MatchLabel.objects.get(decision=decision).label == label


def test_creation_keeps_operator_reason_and_evidence_even_when_canonical_reused(case):
    decision = submit(case, "create")
    assert decision.product_id == case.product.pk
    assert decision.reason.startswith("مشخصات")
    assert decision.evidence["operator_review"]["action"] == "create"
    assert MatchLabel.objects.get(decision=decision).label == "same"


def test_new_canonical_creation_is_fully_audited(case):
    case.product.delete()
    decision = submit(case, "create", product_id=None, candidate_token=None)
    assert decision.decision == "create"
    assert decision.reason.startswith("مشخصات")
    assert decision.evidence["operator_review"]["task_id"] == case.task.pk


def test_insufficient_evidence_preserves_unknowns_membership_and_labels(case):
    case.variant.attributes.pop("package", None)
    case.variant.save(update_fields=["attributes"])
    original = dict(case.variant.attributes)
    decision = submit(case, "insufficient_evidence")
    case.variant.refresh_from_db()
    case.task.refresh_from_db()
    assert decision.decision == "insufficient_evidence"
    assert case.task.status == "deferred" and case.task.resolved_at is None
    assert case.variant.attributes == original and "package" not in case.variant.attributes
    assert case.variant.product_id is None and not case.variant.human_verified
    assert not MatchLabel.objects.exists()
    assert match_variant(case.variant, use_llm=False).pk == case.task.pk
    assert case.variant.reviews.count() == 1
    assert MatchDecision.objects.count() == 1


def test_explicit_reopen_is_audited_and_creates_no_training_label(case):
    submit(case, "insufficient_evidence")
    reopened = submit(case, "reopen", reason="شاهد تکمیلی برای بررسی دوباره موجود است")
    case.task.refresh_from_db()
    assert reopened.decision == "reopen" and case.task.status == "pending"
    assert reopened.evidence["operator_review"]["status_before"] == "deferred"
    assert not MatchLabel.objects.exists()
    submit(case)
    assert MatchLabel.objects.count() == 1


@pytest.mark.parametrize("action", ["approve", "reject", "create", "insufficient_evidence"])
def test_deferred_review_cannot_be_decided_without_explicit_reopen(case, action):
    submit(case, "insufficient_evidence")
    with pytest.raises(ValidationError):
        submit(case, action)
    assert MatchDecision.objects.count() == 1
    assert not MatchLabel.objects.exists()


@pytest.mark.parametrize("action", ["approve", "reject", "create", "insufficient_evidence"])
def test_repeated_old_submission_does_not_duplicate_decisions(case, action):
    token = review_token(case.task)
    submit(case, action, token=token)
    with pytest.raises(ValidationError):
        submit(case, action, token=token)
    assert MatchDecision.objects.count() == 1


@pytest.mark.parametrize("change", ["attributes", "title", "page", "review", "superseded"])
def test_changed_source_or_review_rejects_stale_form_atomically(case, change):
    token = review_token(case.task)
    if change == "attributes":
        case.variant.attributes["storage_gb"] = 512
        case.variant.save(update_fields=["attributes"])
    elif change == "title":
        case.variant.title = "Changed source title"
        case.variant.save(update_fields=["title"])
    elif change == "page":
        case.variant.page.title = "Changed source page"
        # last_seen_at is part of the version token, even if identity stays the same.
        from django.utils import timezone

        case.variant.page.last_seen_at = timezone.now()
        case.variant.page.save(update_fields=["title", "last_seen_at"])
    elif change == "review":
        case.task.evidence = {"missing": ["package"]}
        case.task.save(update_fields=["evidence"])
    else:
        case.variant.is_current = False
        case.variant.save(update_fields=["is_current"])
    with pytest.raises(ValidationError):
        submit(case, token=token)
    assert not MatchDecision.objects.exists() and not MatchLabel.objects.exists()


def test_changed_canonical_rejects_stale_candidate_selection(case):
    token = product_token(case.product)
    case.product.attributes["region"] = "europe"
    case.product.save(update_fields=["attributes"])
    with pytest.raises(ValidationError):
        submit(case, candidate_token=token)
    assert not MatchDecision.objects.exists()


@pytest.mark.parametrize("action", ["approve", "reject", "create"])
def test_missing_reason_or_reference_cannot_be_silently_truncated_or_invented(case, action):
    for kwargs in (
        {"reason": ""},
        {"reason": "x" * 2001},
        {"evidence_reference": ""},
        {"evidence_reference": "x" * 2001},
    ):
        with pytest.raises(ValidationError):
            submit(case, action, **kwargs)
    assert not MatchDecision.objects.exists() and not MatchLabel.objects.exists()


@pytest.mark.parametrize("field", ["is_staff", "is_active"])
def test_non_operator_cannot_call_service(case, field):
    setattr(case.actor, field, False)
    with pytest.raises(ValidationError):
        submit(case)
    assert not MatchDecision.objects.exists()


@pytest.mark.parametrize("action", ["approve", "reject", "create", "insufficient_evidence"])
def test_undo_has_reason_and_restores_same_review_without_duplicate(case, action):
    decision = submit(case, action)
    undone = undo_operator_decision(
        decision.pk,
        actor=case.actor,
        reason="شاهد ثبت‌شده نیازمند بررسی مجدد است",
        token=decision_token(decision),
    )
    case.task.refresh_from_db()
    case.variant.refresh_from_db()
    decision.refresh_from_db()
    assert undone.reason.startswith("شاهد") and decision.reverted_at
    assert case.task.status == "pending" and case.variant.reviews.count() == 1
    assert case.variant.product_id is None and not case.variant.human_verified
    assert not MatchLabel.objects.filter(is_active=True).exists()
    assert "undo_source" in undone.evidence


def test_undo_reopen_restores_deferred_review_without_label(case):
    submit(case, "insufficient_evidence")
    decision = submit(case, "reopen")
    undo_operator_decision(
        decision.pk,
        actor=case.actor,
        reason="شاهد تازه همچنان برای تصمیم کافی نیست",
        token=decision_token(decision),
    )
    case.task.refresh_from_db()
    assert case.task.status == "deferred"
    assert not MatchLabel.objects.exists()
    assert match_variant(case.variant, use_llm=False).pk == case.task.pk


def test_stale_undo_cannot_override_newer_review_action(case):
    deferred = submit(case, "insufficient_evidence")
    token = decision_token(deferred)
    submit(case, "reopen")
    with pytest.raises(ValidationError):
        undo_operator_decision(
            deferred.pk, actor=case.actor, reason="بازبینی تصمیم قدیمی", token=token
        )
    assert MatchDecision.objects.count() == 2


def test_approval_does_not_fill_missing_package_from_canonical(case):
    case.variant.attributes.pop("package", None)
    case.variant.save(update_fields=["attributes"])
    with pytest.raises(ValidationError):
        submit(case)
    case.variant.refresh_from_db()
    assert "package" not in case.variant.attributes and case.variant.product_id is None
    assert not MatchLabel.objects.exists()


def test_rejection_requires_same_category_even_if_operator_supplies_other_id(case):
    category = Category.objects.create(slug="tablet", name="تبلت")
    case.product.category = category
    case.product.save(update_fields=["category"])
    with pytest.raises(ValidationError):
        submit(case, "reject")
    assert not MatchLabel.objects.exists()


@pytest.mark.parametrize("token", [None, "", "الف" * 64, "a" * 63, "g" * 64])
def test_malformed_version_token_rejected_cleanly(case, token):
    with pytest.raises(ValidationError):
        submit(case, token=token)
    assert not MatchDecision.objects.exists()


@pytest.mark.parametrize("action", ["approve", "reject", "create"])
def test_operator_cannot_mix_demo_and_live_canonical(case, action):
    case.product.is_demo = False
    case.product.save(update_fields=["is_demo"])
    with pytest.raises(ValidationError):
        submit(case, action)
    assert not MatchDecision.objects.exists() and not MatchLabel.objects.exists()


@pytest.mark.parametrize("scope", ["source", "store", "demo"])
def test_inactive_or_hidden_source_cannot_bypass_review_scope(case, settings, scope):
    if scope == "source":
        case.source.enabled = False
        case.source.save(update_fields=["enabled"])
    elif scope == "store":
        case.source.store.is_active = False
        case.source.store.save(update_fields=["is_active"])
    else:
        settings.CATALOG_DEMO_ENABLED = False
    with pytest.raises(ValidationError):
        submit(case)
    assert not MatchDecision.objects.exists()


def test_competing_writer_is_review_error_and_rolls_back_whole_decision(case, monkeypatch):
    from matching.services import approve_match

    def competing_write(*args, **kwargs):
        approve_match(*args, **kwargs)
        raise OperationalError("database is locked")

    monkeypatch.setattr("matching.review.approve_match", competing_write)
    with pytest.raises(ValidationError, match="بررسی"):
        submit(case)
    case.variant.refresh_from_db()
    case.task.refresh_from_db()
    assert case.variant.product_id is None and case.task.status == "pending"
    assert not MatchDecision.objects.exists() and not MatchLabel.objects.exists()


def test_form_token_describes_displayed_objects_without_refreshing_them(case):
    before = review_token(case.task)
    type(case.variant).objects.filter(pk=case.variant.pk).update(title="Unseen changed title")
    assert review_token(case.task) == before
    with pytest.raises(ValidationError):
        submit(case, token=before)


def test_candidate_token_describes_displayed_identity_without_refreshing_it(case):
    before = product_token(case.product)
    BaseProduct.objects.filter(pk=case.product.pk).update(attributes={"storage_gb": 512})
    assert product_token(case.product) == before
    with pytest.raises(ValidationError):
        submit(case, candidate_token=before)


def test_workflow_undo_never_requires_filling_preexisting_unknown_identity(case):
    case.variant.product = case.product
    case.variant.status = "matched"
    case.variant.attributes.pop("package", None)
    case.variant.save(update_fields=["product", "status", "attributes"])
    decision = submit(case, "insufficient_evidence")
    undo_operator_decision(
        decision.pk,
        actor=case.actor,
        reason="صف بررسی باید دوباره باز شود",
        token=decision_token(decision),
    )
    case.variant.refresh_from_db()
    case.task.refresh_from_db()
    assert case.variant.product_id == case.product.pk
    assert "package" not in case.variant.attributes
    assert case.task.status == "pending" and not MatchLabel.objects.exists()


def test_displayed_snapshot_is_used_once_for_form_token(case, monkeypatch):
    from web.review_evidence import build_review_evidence

    shown = build_review_evidence(case.task.variant)
    before = review_token(case.task)

    def unexpected_second_read(*args, **kwargs):
        raise AssertionError("The form must use the same snapshot the operator saw")

    monkeypatch.setattr("matching.evidence.evidence_snapshot_for_variant", unexpected_second_read)
    assert review_token(case.task, source_evidence=shown["token_source"]) == before


def test_new_observation_after_display_makes_old_form_stale(case):
    from web.review_evidence import build_review_evidence

    shown = build_review_evidence(case.task.variant)
    token = review_token(case.task, source_evidence=shown["token_source"])
    prior = case.variant.offers.first().observations.order_by("-pk").first()
    snapshot = PageSnapshot.objects.create(
        page=case.variant.page,
        content_hash="b" * 64,
        raw_data=prior.snapshot.raw_data,
        parser_version="new-test-parser",
    )
    PriceObservation.objects.create(
        offer=prior.offer,
        snapshot=snapshot,
        price_toman=prior.price_toman,
        availability=prior.availability,
        conditions=prior.conditions,
        event_key="new-evidence-observation",
    )
    with pytest.raises(ValidationError):
        submit(case, token=token)
    assert not MatchDecision.objects.exists() and not MatchLabel.objects.exists()


@pytest.mark.parametrize("hidden_side", ["source", "target", "both"])
def test_bulk_merge_cannot_mutate_hidden_demo_products_in_live_mode(
    case, settings, client, hidden_side
):
    # The legacy bulk merge action remains separate from per-variant review, but
    # must use the same visible catalog scope as its product selectors.
    other = BaseProduct.objects.create(
        category=case.product.category,
        title=case.product.title,
        brand=case.product.brand,
        model=case.product.model,
        attributes=case.product.attributes,
        identity_key="legacy-demo-merge-target",
        is_demo=hidden_side in {"target", "both"},
    )
    case.product.is_demo = hidden_side in {"source", "both"}
    case.product.save(update_fields=["is_demo"])
    case.variant.product = case.product
    case.variant.save(update_fields=["product"])
    settings.CATALOG_DEMO_ENABLED = False
    client.force_login(case.actor)

    response = client.post(reverse("merge"), {"source": case.product.pk, "target": other.pk})

    assert response.status_code == 404
    case.product.refresh_from_db()
    other.refresh_from_db()
    case.variant.refresh_from_db()
    assert case.product.is_active and other.is_active
    assert case.variant.product_id == case.product.pk
    assert not MatchDecision.objects.exists() and not MatchLabel.objects.exists()
