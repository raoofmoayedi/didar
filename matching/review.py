"""Evidence-backed operator actions with optimistic checks and immutable audit records."""

import hashlib
import hmac
import json
from functools import wraps

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import OperationalError, transaction
from django.utils import timezone

from catalog.models import CatalogProduct, MatchDecision, RetailerVariant, ReviewTask
from matching.services import (
    _locked,
    _signature,
    _state,
    approve_match,
    create_product_from_variant,
    reject_match,
    undo_decision,
)


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, cls=DjangoJSONEncoder).encode()
    ).hexdigest()


def _source_evidence(variant):
    from matching.evidence import source_evidence_context

    return source_evidence_context(variant)


def _variant_context(variant, *, source_evidence=None):
    return {
        **_signature(variant),
        "is_current": variant.is_current,
        "category_id": variant.category_id,
        "title": variant.title,
        "brand": variant.brand,
        "model": variant.model,
        "attributes": variant.attributes,
        "page_last_seen_at": variant.page.last_seen_at,
        "source_state": {
            "source_id": variant.page.source_id,
            "enabled": variant.page.source.enabled,
            "store_active": variant.page.source.store.is_active,
            "is_demo": variant.page.source.store.is_demo,
        },
        "source_evidence": _source_evidence(variant)
        if source_evidence is None
        else source_evidence,
    }


def _task_context(task, *, source_evidence=None):
    return {
        "id": task.pk,
        "status": task.status,
        "reason": task.reason,
        "evidence": task.evidence,
        "suggested_product_id": task.suggested_product_id,
        "resolved_at": task.resolved_at,
        "variant": _variant_context(task.variant, source_evidence=source_evidence),
    }


def review_token(task, *, source_evidence=None):
    """Hash the displayed task instance; do not silently refresh unseen values."""
    return _digest(_task_context(task, source_evidence=source_evidence))


def product_token(product):
    """Hash the displayed candidate identity and its currently known membership."""
    return _digest(
        {
            "id": product.pk,
            "category_id": product.category_id,
            "brand": product.brand,
            "model": product.model,
            "title": product.title,
            "attributes": product.attributes,
            "identity_key": product.identity_key,
            "is_active": product.is_active,
            "is_demo": product.is_demo,
            "members": list(
                product.variants.filter(is_current=True)
                .order_by("pk")
                .values_list("pk", "identity_hash", "revision")
            ),
        }
    )


def decision_token(decision):
    decision = MatchDecision.objects.select_related("variant__page").get(pk=decision.pk)
    task_id = decision.evidence.get("operator_review", {}).get("task_id")
    task = ReviewTask.objects.filter(pk=task_id, variant=decision.variant).first()
    return _digest(
        {
            "decision_id": decision.pk,
            "reverted_at": decision.reverted_at,
            "variant": _variant_context(decision.variant),
            "task": _task_context(task) if task else None,
        }
    )


def _operator(actor):
    if not (actor and actor.is_authenticated and actor.is_active and actor.is_staff):
        raise ValidationError("ثبت تصمیم فقط برای اپراتور فعال مجاز است.")


def _review_scope(variant):
    source = variant.page.source
    if (
        not source.enabled
        or not source.store.is_active
        or source.store.is_demo
        and not settings.CATALOG_DEMO_ENABLED
    ):
        raise ValidationError("منبع این مورد در محدودهٔ فعال بررسی نیست.")


def _text(value, label, *, minimum=5, maximum=2000):
    if not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum:
        raise ValidationError(f"{label} باید بین {minimum} و {maximum} نویسه باشد.")
    return value.strip()


def _check_token(supplied, actual):
    if (
        not isinstance(supplied, str)
        or len(supplied) != 64
        or any(character not in "0123456789abcdef" for character in supplied)
        or not hmac.compare_digest(supplied, actual)
    ):
        raise ValidationError(
            "اطلاعات بررسی تغییر کرده است؛ صفحه را تازه کنید و دوباره بررسی کنید."
        )


def _report_contention(function):
    """Keep a competing database writer a retryable review error, not a partial action."""

    @wraps(function)
    def guarded(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except OperationalError as error:
            code = getattr(error.__cause__, "sqlstate", None)
            locked = any(
                message in str(error).lower()
                for message in ("database is locked", "database table is locked")
            )
            if locked or code in {"40001", "40P01"}:
                raise ValidationError(
                    "بررسی هم‌زمان در حال تغییر است؛ صفحه را تازه کنید و دوباره بررسی کنید."
                ) from error
            raise

    return guarded


@_report_contention
def submit_review(
    task_id,
    *,
    action,
    actor,
    reason,
    evidence_reference,
    token,
    product_id=None,
    candidate_token=None,
):
    """Apply one explicit operator action; uncertainty never becomes a negative label."""
    _operator(actor)
    if action not in {"approve", "reject", "create", "insufficient_evidence", "reopen"}:
        raise ValidationError("عملیات بررسی معتبر نیست.")
    reason = _text(reason, "علت تصمیم")
    evidence_reference = _text(evidence_reference, "ارجاع شاهد", minimum=3)
    with transaction.atomic():
        variant_id = ReviewTask.objects.values_list("variant_id", flat=True).get(pk=task_id)
        variant = _locked(RetailerVariant(pk=variant_id))
        _review_scope(variant)
        task = ReviewTask.objects.select_for_update().get(pk=task_id)
        task.variant = variant
        _check_token(token, _digest(_task_context(task)))
        expected_status = "deferred" if action == "reopen" else "pending"
        if task.status != expected_status:
            raise ValidationError("این مورد در وضعیت مناسب برای این تصمیم نیست.")
        product = None
        if action in {"approve", "reject"}:
            try:
                numeric_id = int(product_id)
            except (TypeError, ValueError):
                raise ValidationError("محصول پایه را انتخاب کنید.") from None
            product = (
                CatalogProduct.objects.select_for_update(of=("self",))
                .select_related("category")
                .filter(pk=numeric_id, is_active=True)
                .first()
            )
            if product is None or product.category_id != variant.category_id:
                raise ValidationError("محصول انتخاب‌شده فعال و هم‌دسته نیست.")
            if product.is_demo != variant.page.source.store.is_demo:
                raise ValidationError("دادهٔ نمایشی و واقعی را نمی‌توان به یکدیگر مرتبط کرد.")
            _check_token(candidate_token, product_token(product))
        status_after = {
            "insufficient_evidence": "deferred",
            "reopen": "pending",
        }.get(action, "resolved")
        evidence = {
            "operator_review": {
                "task_id": task.pk,
                "action": action,
                "status_before": task.status,
                "status_after": status_after,
                "review_reason": task.reason,
                "review_evidence": task.evidence,
                "evidence_reference": evidence_reference,
                "source": _source_evidence(variant),
                "candidate_id": product.pk if product else None,
                "candidate_token": candidate_token if product else None,
            }
        }
        if action == "approve":
            decision = approve_match(
                variant, product, actor=actor, reason=reason, evidence=evidence
            )
        elif action == "reject":
            decision = reject_match(variant, product, actor=actor, reason=reason, evidence=evidence)
        elif action == "create":
            create_product_from_variant(variant, actor=actor, reason=reason, evidence=evidence)
            decision = variant.decisions.order_by("-pk").first()
        else:
            # A workflow decision changes no identity, membership, human verification,
            # or training labels. Existing data remains exactly as observed.
            state = _state(variant)
            decision = MatchDecision.objects.create(
                variant=variant,
                product=variant.product,
                previous_product=variant.product,
                method="human",
                decision=action,
                actor=actor,
                reason=reason,
                evidence={**evidence, "state_before": state, "state_after": state},
            )
        task.status = status_after
        task.resolved_at = timezone.now() if status_after == "resolved" else None
        task.save(update_fields=["status", "resolved_at"])
        return decision


@_report_contention
def undo_operator_decision(decision_id, *, actor, reason, token):
    """Undo the latest applicable decision and retain the operator's explanation."""
    _operator(actor)
    reason = _text(reason, "علت بازگردانی")
    with transaction.atomic():
        variant_id = MatchDecision.objects.values_list("variant_id", flat=True).get(pk=decision_id)
        variant = _locked(RetailerVariant(pk=variant_id))
        _review_scope(variant)
        decision = MatchDecision.objects.select_for_update().get(pk=decision_id)
        task_id = decision.evidence.get("operator_review", {}).get("task_id")
        task = ReviewTask.objects.select_for_update().filter(pk=task_id, variant=variant).first()
        _check_token(token, decision_token(decision))
        if task and task.status != decision.evidence["operator_review"]["status_after"]:
            raise ValidationError("وضعیت بررسی تغییر کرده است؛ بازگردانی این تصمیم امن نیست.")
        return undo_decision(
            decision,
            actor=actor,
            reason=reason,
            evidence={"undo_source": _source_evidence(variant)},
        )
