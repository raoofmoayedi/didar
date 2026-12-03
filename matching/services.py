"""Matching and reversible human decisions with immutable membership history."""

import hashlib
import json
import logging
import math
import pickle
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from catalog.comparison_identity import (
    canonical_attributes,
    catalog_identity,
    comparison_conflicts,
    comparison_identity,
    is_comparison_catalog,
)
from catalog.models import (
    CatalogProduct,
    MatchDecision,
    MatchLabel,
    ProductFamily,
    RetailerVariant,
    ReviewTask,
)
from catalog.profiles import identity_key, normalize_brand, normalize_text
from matching.features import entity, hard_conflicts, missing, retrieve_candidates
from matching.ml import load_model, score_pairs

logger = logging.getLogger(__name__)


def _state(variant):
    return {
        "product_id": variant.product_id,
        "status": variant.status,
        "human_verified": variant.human_verified,
    }


def _signature(variant):
    return {
        "identity_hash": variant.identity_hash,
        "revision": variant.revision,
        **_state(variant),
        "last_decision_id": variant.decisions.order_by("-pk").values_list("pk", flat=True).first(),
    }


def _latest_human_record(variant):
    record = variant.decisions.order_by("-pk").first()
    if record is None:
        raise ValidationError(
            "Human-verified state has no audit decision; staff repair is required."
        )
    return record


def _validate_cluster(values):
    """Accumulate known fields so unknown values cannot mask member conflicts."""
    from catalog.exact_identity import EXACT_CONTRACT, strict_identity

    values = list(values)
    canonicals = [
        value for value in values if isinstance(value, CatalogProduct) and is_comparison_catalog(value)
    ]
    if canonicals:
        # Canonical comparison keys deliberately exclude supplementary fields.
        # All known observations, however, must agree across the entire cohort.
        aggregate = None
        key = category = None
        contract = canonicals[0].attributes["comparison_contract"]
        for value in values:
            current = comparison_identity(
                value.category.slug,
                value.brand,
                value.model,
                entity(value)["attributes"],
                contract=contract,
                title=value.title,
            )
            if (
                not current.eligible
                or key is not None
                and (category != current.category or key != current.key)
                or isinstance(value, CatalogProduct)
                and is_comparison_catalog(value)
                and value.identity_key != current.key
            ):
                raise ValidationError("Exact comparison identity is incomplete or inconsistent.")
            if aggregate is not None and comparison_conflicts(
                current.category, aggregate, current.attributes
            ):
                raise ValidationError("Conflicting observed specifications exist in this cluster.")
            category, key = current.category, current.key
            aggregate = {**(aggregate or {}), **current.attributes}
        return
    exact_keys = []
    exact_contract = any(
        isinstance(value.attributes, dict)
        and value.attributes.get("identity_contract") == EXACT_CONTRACT
        for value in values
    )
    aggregate = None
    for value in values:
        current = entity(value)
        if missing(current):
            raise ValidationError("A cluster member is missing required identity fields.")
        if exact_contract:
            exact_keys.append(
                strict_identity(
                    current["category"], current["brand"], current["model"], current["attributes"]
                ).key
            )
        if aggregate is None:
            aggregate = current
            continue
        if hard_conflicts(aggregate, current):
            raise ValidationError("Conflicting technical identities exist in this cluster.")
        aggregate["attributes"] = {**aggregate["attributes"], **current["attributes"]}
    if exact_contract and (None in exact_keys or len(set(exact_keys)) != 1):
        raise ValidationError("Exact identity is incomplete or inconsistent in this cluster.")


def _locked(variant):
    value = (
        RetailerVariant.objects.select_for_update(of=("self",))
        .select_related("category", "page__source__store")
        .get(pk=variant.pk)
    )
    if not value.is_current:
        raise ValidationError("این نسخه قدیمی است؛ نسخه جاری را بررسی کنید.")
    return value


def _validate_pair(variant, product, *, cluster=True):
    if not product.is_active:
        raise ValidationError("کالای مقصد غیرفعال است.")
    source_is_demo = (
        variant.page.source.store.is_demo if isinstance(variant, RetailerVariant) else variant.is_demo
    )
    if product.is_demo != source_is_demo:
        raise ValidationError("دادهٔ نمایشی و واقعی را نمی‌توان به یکدیگر مرتبط کرد.")
    from catalog.source_scope import compatible_source_member, is_source_scoped

    if is_source_scoped(product) or (isinstance(variant, CatalogProduct) and is_source_scoped(variant)):
        if not isinstance(variant, RetailerVariant) or not compatible_source_member(product, variant):
            raise ValidationError("A source-scoped product cannot be merged across selected options.")
        if cluster and any(
            not compatible_source_member(product, member)
            for member in product.variants.filter(is_current=True).exclude(pk=variant.pk).select_related("category")
        ):
            raise ValidationError("Marketplace option membership conflicts.")
        return
    if is_comparison_catalog(product):
        if variant.category_id != product.category_id:
            raise ValidationError("Categories differ.")
        left, right = catalog_identity(product, variant), catalog_identity(product)
        conflicts = comparison_conflicts(right.category, left.attributes, right.attributes)
        if conflicts:
            raise ValidationError("تعارض مشخصات هویتی: " + ", ".join(conflicts))
        if not left.eligible or left.key != right.key or right.key != product.identity_key:
            raise ValidationError("Exact comparison identity is incomplete or differs.")
        if (
            isinstance(variant, RetailerVariant)
            and not source_is_demo
            and (left.package_basis != "declared" or left.profile_identifier)
        ):
            from matching.exact_catalog import _source_proof

            if _source_proof(variant, left) is None:
                raise ValidationError("Selected package and identity evidence is required.")
    else:
        absent = missing(variant) + ["product." + key for key in missing(product)]
        if absent:
            raise ValidationError("مشخصات هویتی ناقص است: " + ", ".join(absent))
        conflicts = hard_conflicts(variant, product)
        if conflicts:
            raise ValidationError("تعارض مشخصات هویتی: " + ", ".join(conflicts))
        # Existing canonical keys retain their original exact-v2 policy.
        if any(
            isinstance(value.attributes, dict)
            and value.attributes.get("identity_contract") == "exact-v2"
            for value in (variant, product)
        ):
            from catalog.exact_identity import strict_identity

            left, right = (
                strict_identity(value.category.slug, value.brand, value.model, value.attributes)
                for value in (variant, product)
            )
            if not left.eligible or left.key != right.key:
                raise ValidationError("Exact identity is incomplete or differs between variants.")
    if cluster:
        # Compare against every current member too: an incomplete canonical must
        # never act as an unknown bridge between incompatible known variants.
        members = (
            product.variants.filter(is_current=True)
            .exclude(pk=variant.pk)
            .select_related("category")
        )
        _validate_cluster([product, variant, *members])


def _resolve_reviews(variant):
    variant.reviews.filter(status__in=["pending", "deferred"]).update(
        status="resolved", resolved_at=timezone.now()
    )


def _record(
    variant,
    product,
    *,
    method,
    decision="match",
    actor=None,
    reason="",
    score=None,
    evidence=None,
    version="",
    human=None,
):
    before = _state(variant)
    previous_id = variant.product_id
    if decision in ("match", "create", "merge"):
        variant.product = product
        variant.status = "matched"
    elif decision == "reject":
        if variant.product_id == product.pk:
            variant.product = None
        variant.status = "matched" if variant.product_id else "rejected"
    if human is not None:
        variant.human_verified = human
    variant.save(update_fields=["product", "status", "human_verified"])
    detail = dict(evidence or {})
    detail.update(
        state_before=before,
        state_after=_state(variant),
        superseded_label_ids=list(
            MatchLabel.objects.filter(variant=variant, product=product, is_active=True).values_list(
                "pk", flat=True
            )
        ),
    )
    record = MatchDecision.objects.create(
        variant=variant,
        product=product,
        previous_product_id=previous_id,
        method=method,
        decision=decision,
        actor=actor,
        reason=reason,
        score=score,
        evidence=detail,
        model_version=version,
    )
    _resolve_reviews(variant)
    return record


def _label(record, label, actor):
    # A fresh explicit decision supersedes older labels for this pair.
    MatchLabel.objects.filter(
        variant=record.variant, product=record.product, is_active=True
    ).update(is_active=False)
    return MatchLabel.objects.create(
        variant=record.variant,
        product=record.product,
        label=label,
        actor=actor,
        decision=record,
    )


def _review(variant, reason, evidence=None, suggested=None, expected=None):
    with transaction.atomic():
        locked = _locked(variant)
        if locked.human_verified:
            return _latest_human_record(locked)
        if expected is not None and _signature(locked) != expected:
            raise ValidationError("وضعیت تطبیق هم‌زمان تغییر کرده است؛ دوباره بررسی کنید.")
        deferred = locked.reviews.filter(status="deferred").order_by("pk").first()
        if deferred:
            return deferred
        task = locked.reviews.filter(status="pending").order_by("pk").first()
        if task:
            task.reason, task.evidence, task.suggested_product = reason, evidence or {}, suggested
            task.save(update_fields=["reason", "evidence", "suggested_product"])
        else:
            task = ReviewTask.objects.create(
                variant=locked, suggested_product=suggested, reason=reason, evidence=evidence or {}
            )
        if not locked.product_id:
            locked.status = "review"
            locked.save(update_fields=["status"])
        return task


def _automatic(variant, product, expected, *, method, score, evidence, version=""):
    with transaction.atomic():
        locked = _locked(variant)
        if locked.human_verified:
            return _latest_human_record(locked)
        if _signature(locked) != expected:
            raise ValidationError("وضعیت تطبیق هم‌زمان تغییر کرده است؛ دوباره بررسی کنید.")
        # Lock the canonical before validating its cluster, serializing assignments.
        product = (
            CatalogProduct.objects.select_for_update(of=("self",))
            .select_related("category")
            .get(pk=product.pk)
        )
        try:
            _validate_pair(locked, product)
        except ValidationError:
            return _review(locked, "cluster_changed_during_matching", evidence, expected=expected)
        return _record(
            locked,
            product,
            method=method,
            score=score,
            evidence=evidence,
            version=version,
            human=False,
        )


def match_variant(variant, *, use_llm=False, full_llm_analysis=False):
    variant = RetailerVariant.objects.select_related("category", "page__source__store").get(
        pk=variant.pk
    )
    if not variant.is_current:
        raise ValidationError("نسخه قدیمی قابل تطبیق نیست.")
    if variant.human_verified:
        return _latest_human_record(variant)
    deferred = variant.reviews.filter(status="deferred").order_by("pk").first()
    if deferred:
        return deferred
    if variant.product_id:
        record = variant.decisions.order_by("-pk").first()
        if record and record.evidence.get("state_after") == _state(variant):
            return record
    expected = _signature(variant)
    try:
        absent = missing(variant)
    except (ValueError, TypeError):
        return _review(
            variant,
            "invalid_identity",
            {"error": "Invalid category or technical attributes."},
            expected=expected,
        )
    if absent and variant.page.source.store.is_demo:
        return _review(variant, "missing_identity", {"missing": absent}, expected=expected)
    if entity(variant)["attributes"].get("authenticity") == "replica":
        return _review(
            variant,
            "replica_requires_review",
            {"authenticity": "replica", "policy": "copies_are_not_original_product_offers"},
            expected=expected,
        )
    if not variant.page.source.store.is_demo:
        from matching.exact_catalog import match_exact_live

        return match_exact_live(
            variant, expected, use_llm=use_llm, full_llm_analysis=full_llm_analysis
        )
    provenance = variant.attributes.get("source_identity", {})
    source = variant.page.source
    if (
        source.adapter in {"technolife", "farnaa", "phone-jsonld"}
        and source.config.get("allow_structured_identity") is True
        and isinstance(provenance, dict)
        and provenance.get("adapter") == source.adapter
        and provenance.get("version") == 1
        and variant.attributes.get("package") == "standard"
        and len(variant.model) < 150
        and (
            variant.category.slug != "phone"
            or all(key in variant.attributes for key in ("ram_gb", "network"))
        )
    ):
        # This is explicit structured-identity cataloging, not an ML prediction.
        # Exact normalized keys reuse a canonical; hard conflicts still reject.
        create_product_from_variant(variant)
        return variant.decisions.order_by("-pk").first()
    candidates = retrieve_candidates(variant)
    blocked, eligible = [], []
    for product in candidates:
        try:
            conflicts, absent_product = hard_conflicts(variant, product), missing(product)
        except (ValueError, TypeError):
            blocked.append(
                {"product_id": product.pk, "conflicts": ["invalid_identity"], "missing": []}
            )
            continue
        if conflicts or absent_product:
            blocked.append(
                {"product_id": product.pk, "conflicts": conflicts, "missing": absent_product}
            )
            continue
        try:
            _validate_pair(variant, product)
        except (ValidationError, ValueError, TypeError):
            blocked.append(
                {"product_id": product.pk, "conflicts": ["cluster_identity"], "missing": []}
            )
        else:
            eligible.append(product)
    evidence = {
        "blocked_candidates": blocked,
        "candidate_count": len(candidates),
        "policy": "strict-identity-v1",
    }
    if not eligible:
        return _review(
            variant, "hard_conflict" if blocked else "no_candidates", evidence, expected=expected
        )
    probabilities = []
    try:
        artifact = load_model()
        if artifact:
            probabilities = score_pairs(artifact, [(variant, product) for product in eligible])
            if len(probabilities) != len(eligible) or any(
                type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1
                for value in probabilities
            ):
                raise ValueError("Malformed model probabilities")
    except (
        OSError,
        ValueError,
        EOFError,
        ImportError,
        pickle.UnpicklingError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        OverflowError,
        RuntimeError,
    ):
        logger.warning("Matcher artifact unavailable; routing to deterministic review")
        artifact = None
        evidence["model_error"] = "artifact_unavailable"
    if artifact:
        ranked = sorted(zip(probabilities, eligible), key=lambda item: (-item[0], item[1].pk))
        score, best = ranked[0]
        margin = score - ranked[1][0] if len(ranked) > 1 else score
        evidence.update(
            scores=[{"product_id": product.pk, "score": value} for value, product in ranked],
            dataset_kind=artifact["dataset_kind"],
            margin=margin,
        )
        eligible = [item[1] for item in ranked]
        synthetic_live = (
            artifact["dataset_kind"] == "synthetic" and not variant.page.source.store.is_demo
        )
        if synthetic_live:
            evidence["model_gate"] = "synthetic_model_cannot_auto_match_live_data"
        if (
            not synthetic_live
            and score >= getattr(settings, "MATCH_AUTO_THRESHOLD", 0.96)
            and margin >= getattr(settings, "MATCH_MIN_MARGIN", 0.08)
        ):
            return _automatic(
                variant,
                best,
                expected,
                method="ml",
                score=score,
                evidence=evidence,
                version=artifact["version"],
            )
    else:
        evidence["model_gate"] = "model_not_trained"
    return _review(
        variant,
        "deterministic_review_required",
        evidence,
        suggested=eligible[0],
        expected=expected,
    )


def approve_match(variant, product, *, actor=None, reason="", evidence=None):
    with transaction.atomic():
        variant = _locked(variant)
        product = (
            CatalogProduct.objects.select_for_update(of=("self",))
            .select_related("category")
            .get(pk=product.pk)
        )
        _validate_pair(variant, product)
        record = _record(
            variant,
            product,
            method="human",
            actor=actor,
            reason=reason,
            evidence=evidence,
            human=True,
        )
        _label(record, "same", actor)
        return record


def _catalog_product(variant, brand, model, attrs, key):
    family_key = hashlib.sha256(
        json.dumps(
            [variant.category.slug, brand, model], ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()
    family = ProductFamily.objects.filter(
        category=variant.category, brand=brand, model=model
    ).first()
    if family is None:
        family, _ = ProductFamily.objects.get_or_create(
            key=family_key,
            defaults={
                "category": variant.category,
                "brand": brand,
                "model": model,
                "title": (variant.brand + " " + variant.model).strip(),
            },
        )
    product, created = CatalogProduct.objects.get_or_create(
        identity_key=key,
        defaults={
            "category": variant.category,
            "family": family,
            "title": variant.title[:255],
            "brand": brand,
            "model": model,
            "attributes": attrs,
            "image_url": variant.image_url,
            "is_demo": variant.page.source.store.is_demo,
        },
    )
    return CatalogProduct.objects.select_for_update(of=("self",)).select_related("category").get(
        pk=product.pk
    ), created


def create_product_from_variant(variant, *, actor=None, reason="", evidence=None):
    with transaction.atomic():
        variant = _locked(variant)
        if variant.human_verified and actor is None:
            if variant.product_id:
                return variant.product
            raise ValidationError("رد انسانی را تنها با تصمیم انسانی جدید می‌توان تغییر داد.")
        attrs = entity(variant)["attributes"]
        brand, model = normalize_brand(variant.brand), normalize_text(variant.model)
        if not variant.page.source.store.is_demo and attrs.get("identity_contract") == "exact-v2":
            from matching.exact_catalog import _catalog_candidates, _source_proof, _usable_canonical

            exact = comparison_identity(
                variant.category.slug, brand, model, attrs, title=variant.title
            )
            if not exact.eligible:
                raise ValidationError(
                    "Exact identity is incomplete: " + ", ".join([*exact.missing, *exact.errors])
                )
            if (
                exact.package_basis != "declared" or exact.profile_identifier
            ) and not _source_proof(variant, exact):
                raise ValidationError("Selected package and identity evidence is required.")
            candidates = _catalog_candidates(variant, exact)
            if len(candidates) > 1 or any(
                not _usable_canonical(candidate, variant, exact) for candidate in candidates
            ):
                raise ValidationError("An existing canonical requires reverification.")
            attrs, key = (
                (candidates[0].attributes, candidates[0].identity_key)
                if candidates
                else (canonical_attributes(exact), exact.key)
            )
        elif attrs.get("identity_contract") == "exact-v2":
            from catalog.exact_identity import strict_identity

            exact = strict_identity(
                variant.category.slug, variant.brand, variant.model, variant.attributes
            )
            if not exact.eligible:
                raise ValidationError(
                    "Exact identity is incomplete: " + ", ".join([*exact.missing, *exact.errors])
                )
            attrs = {
                k: v
                for k, v in exact.attributes.items()
                if k not in ("color", "warranty", "condition", "source_identity")
            }
            key = exact.key
        else:
            absent = missing(variant)
            if absent:
                raise ValidationError("برای ساخت کالا مشخصات را کامل کنید: " + ", ".join(absent))
            attrs = {
                k: v
                for k, v in attrs.items()
                if k not in ("color", "warranty", "condition", "registration", "source_identity")
            }
            key = identity_key(variant.category.slug, brand, model, attrs)
        product, created = _catalog_product(variant, brand, model, attrs, key)
        _validate_pair(variant, product)
        record = _record(
            variant,
            product,
            method="human" if actor else "catalog",
            decision="create" if created else "match",
            actor=actor,
            reason=reason or "canonical_identity",
            human=bool(actor),
            evidence={**(evidence or {}), "identity_key": key},
        )
        if actor:
            _label(record, "same", actor)
        return product


def reject_match(variant, product, *, actor=None, reason="", evidence=None):
    with transaction.atomic():
        variant = _locked(variant)
        record = _record(
            variant,
            product,
            method="human",
            decision="reject",
            actor=actor,
            reason=reason,
            evidence=evidence,
            human=True,
        )
        _label(record, "different", actor)
        return record


def undo_decision(decision, *, actor=None, reason="", evidence=None):
    with transaction.atomic():
        # Follow the same variant-first lock order as every mutation.
        actual_variant_id = MatchDecision.objects.values_list("variant_id", flat=True).get(
            pk=decision.pk
        )
        variant = _locked(RetailerVariant(pk=actual_variant_id))
        decision = MatchDecision.objects.select_for_update().get(pk=decision.pk)
        latest = variant.decisions.order_by("-pk").first()
        if decision.reverted_at or latest.pk != decision.pk:
            raise ValidationError("فقط آخرین تصمیمِ بازگردانده‌نشده قابل بازگردانی است.")
        if decision.decision == "undo":
            raise ValidationError("برای تغییر نتیجه بازگردانی، تصمیم جدید ثبت کنید.")
        before = decision.evidence.get("state_before")
        after = decision.evidence.get("state_after")
        if not before or not after or _state(variant) != after:
            raise ValidationError("وضعیت کالا پس از این تصمیم تغییر کرده است؛ بازگردانی امن نیست.")
        previous = None
        if before["product_id"]:
            previous = (
                CatalogProduct.objects.select_for_update(of=("self",))
                .select_related("category")
                .get(pk=before["product_id"])
            )
            if decision.decision == "merge":
                newest_merge = (
                    MatchDecision.objects.filter(
                        decision="merge", evidence__merge_source=previous.pk
                    )
                    .order_by("-pk")
                    .first()
                )
                batch = decision.evidence.get("merge_batch")
                same_operation = newest_merge is not None and (
                    newest_merge.evidence.get("merge_batch") == batch
                    if batch
                    else newest_merge.pk == decision.pk
                )
                if not same_operation:
                    raise ValidationError(
                        "The source product has undergone a newer merge; this undo is stale."
                    )
            if (
                not previous.is_active
                and decision.decision == "merge"
                and previous.pk == decision.evidence.get("merge_source")
            ):
                previous.is_active = True
                previous.save(update_fields=["is_active"])
            # Workflow-only decisions never changed cluster membership. Their undo
            # must preserve existing unknowns rather than demand fabricated identity.
            workflow_only = decision.decision in {"insufficient_evidence", "reopen"}
            if not (workflow_only and before == after):
                _validate_pair(variant, previous)
        variant.product = previous
        variant.status, variant.human_verified = before["status"], before["human_verified"]
        variant.save(update_fields=["product", "status", "human_verified"])
        decision.reverted_at = timezone.now()
        decision.save(update_fields=["reverted_at"])
        MatchLabel.objects.filter(decision=decision).update(is_active=False)
        MatchLabel.objects.filter(
            pk__in=decision.evidence.get("superseded_label_ids", []),
            variant=variant,
            product=decision.product,
            decision__reverted_at__isnull=True,
        ).update(is_active=True)
        record = MatchDecision.objects.create(
            variant=variant,
            product=previous,
            previous_product_id=after["product_id"],
            method="human",
            decision="undo",
            actor=actor,
            reason=reason or "undo:" + str(decision.pk),
            evidence={
                **(evidence or {}),
                "undone_decision": decision.pk,
                "state_before": after,
                "state_after": _state(variant),
            },
        )
        review_state = decision.evidence.get("operator_review", {})
        review_task = None
        if review_state.get("task_id"):
            review_task = (
                ReviewTask.objects.select_for_update()
                .filter(pk=review_state["task_id"], variant=variant)
                .first()
            )
        if review_task:
            review_task.status = review_state.get("status_before", "pending")
            review_task.resolved_at = None
            review_task.save(update_fields=["status", "resolved_at"])
        elif (
            not variant.product_id
            and not variant.human_verified
            and not variant.reviews.filter(status__in=["pending", "deferred"]).exists()
        ):
            ReviewTask.objects.create(
                variant=variant, reason="decision_undone", evidence={"decision_id": decision.pk}
            )
        return record


def merge_products(source, target, *, actor=None):
    if source.pk == target.pk:
        raise ValidationError("مبدأ و مقصد باید متفاوت باشند.")
    with transaction.atomic():
        # Variant-first lock order matches approve/automatic/undo.
        variants = list(
            RetailerVariant.objects.select_for_update(of=("self",))
            .filter(product_id__in=[source.pk, target.pk], is_current=True)
            .select_related("category", "page__source__store")
            .order_by("pk")
        )
        products = {
            product.pk: product
            for product in CatalogProduct.objects.select_for_update(of=("self",))
            .filter(pk__in=[source.pk, target.pk])
            .select_related("category")
            .order_by("pk")
        }
        source, target = products[source.pk], products[target.pk]
        current_ids = set(
            RetailerVariant.objects.filter(
                product_id__in=[source.pk, target.pk], is_current=True
            ).values_list("pk", flat=True)
        )
        if current_ids != {variant.pk for variant in variants}:
            raise ValidationError("اعضای گروه هم‌زمان تغییر کرده‌اند؛ ادغام را دوباره بررسی کنید.")
        if not source.is_active:
            raise ValidationError("کالای مبدأ غیرفعال است.")
        _validate_pair(source, target, cluster=False)
        if not any(variant.product_id == source.pk for variant in variants):
            raise ValidationError(
                "A product without current members cannot be merged without an audit trail."
            )
        _validate_cluster([source, target, *variants])
        batch = uuid.uuid4().hex
        records = []
        for variant in variants:
            if variant.product_id != source.pk:
                continue
            record = _record(
                variant,
                target,
                method="human",
                decision="merge",
                actor=actor,
                human=True,
                evidence={
                    "merge_source": source.pk,
                    "merge_target": target.pk,
                    "merge_batch": batch,
                },
            )
            _label(record, "same", actor)
            records.append(record)
        source.is_active = False
        source.save(update_fields=["is_active"])
        return records
