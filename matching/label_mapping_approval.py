"""Approve a reusable source-label interpretation against its original evidence."""

from copy import deepcopy

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from catalog.models import PageSnapshot, PriceObservation, ReviewTask, Source, SourceVariant
from catalog.profiles import EXACT_FIELDS
from ingestion.approved_identity_mapping import normalize_source_label
from ingestion.identity_evidence import snapshot_identity_evidence
from matching.llm_label_mapping import label_mapping_payload, validate_mappings


def approve_identity_label_mapping(review_id, label, field, *, actor=None):
    """Save a reviewed semantic mapping, scoped to one source and category.

    The approval changes configuration for subsequent crawls. Existing source
    observations, variant identities and catalog memberships stay immutable.
    """
    if actor is not None and (
        not actor.is_active or not actor.is_staff or not actor.has_perm("catalog.change_source")
    ):
        raise PermissionDenied("اجازهٔ تغییر تنظیمات منبع را ندارید.")
    normalized_label = normalize_source_label(label)
    if not normalized_label or not isinstance(field, str):
        raise ValidationError("نام فیلد منبع یا مشخصهٔ مقصد معتبر نیست.")
    original = (
        ReviewTask.objects.filter(pk=review_id)
        .values("variant_id", "variant__page__source_id")
        .first()
    )
    if original is None:
        raise ValidationError("پروندهٔ بررسی پیدا نشد.")

    with transaction.atomic():
        source = (
            Source.objects.select_for_update()
            .select_related("store")
            .get(pk=original["variant__page__source_id"])
        )
        variant = (
            SourceVariant.objects.select_for_update(of=("self",))
            .select_related("category", "page__source__store")
            .get(pk=original["variant_id"])
        )
        task = ReviewTask.objects.select_for_update().get(pk=review_id)
        category = variant.category.slug
        if (
            task.variant_id != variant.pk
            or task.status != "pending"
            or not variant.is_current
            or not source.enabled
            or not source.store.is_active
            or source.store.is_demo
            or field not in EXACT_FIELDS.get(category, ())
        ):
            raise ValidationError("این پرونده برای تأیید نگاشت معتبر یا جاری نیست.")
        result = task.evidence.get("label_mapping_candidates") or task.evidence.get(
            "llm_label_mappings", {}
        )
        if not isinstance(result, dict) or not isinstance(result.get("mappings"), list):
            raise ValidationError("پیشنهاد معتبر نگاشت در پرونده وجود ندارد.")
        candidates = [
            mapping
            for mapping in result["mappings"]
            if isinstance(mapping, dict)
            and normalize_source_label(mapping.get("label")) == normalized_label
            and mapping.get("field") == field
        ]
        if len(candidates) != 1:
            raise ValidationError("این نگاشت به‌طور یکتا در پیشنهاد ثبت‌شده وجود ندارد.")
        proposal = candidates[0]

        config = deepcopy(source.config)
        if not isinstance(config, dict):
            raise ValidationError("تنظیمات منبع معتبر نیست.")
        mappings = config.setdefault("identity_label_map", {})
        if not isinstance(mappings, dict):
            raise ValidationError("تنظیمات نگاشت منبع معتبر نیست.")
        category_map = mappings.setdefault(category, {})
        if not isinstance(category_map, dict):
            raise ValidationError("تنظیمات نگاشت دسته معتبر نیست.")
        if normalized_label in category_map:
            existing = category_map[normalized_label]
            existing_field = existing.get("field") if isinstance(existing, dict) else existing
            if existing_field == field:
                return False
            raise ValidationError("این نام فیلد پیش‌تر برای مشخصه‌ای متفاوت تأیید شده است.")

        _, permitted, context = label_mapping_payload(variant, [field])
        recorded = result.get("source")
        relevant = ("variant_id", "revision", "identity_hash", "page_id")
        if (
            not isinstance(recorded, dict)
            or not context.get("content_hash")
            or not recorded.get("content_hash")
            or type(recorded.get("snapshot_id")) is not int
            or type(recorded.get("observation_id")) is not int
            or any(recorded.get(key) != context.get(key) for key in relevant)
        ):
            raise ValidationError(
                "شاهد نسخه از زمان پیشنهاد مدل تغییر کرده است؛ دوباره بررسی کنید."
            )
        # A new price/stock observation can change the page hash without
        # changing what the selected SKU says. Confirm the original immutable
        # observation and compare selected evidence, not just the page hash.
        original_snapshot = PageSnapshot.objects.filter(
            pk=recorded.get("snapshot_id"),
            page_id=variant.page_id,
            content_hash=recorded["content_hash"],
        ).first()
        current_snapshot = PageSnapshot.objects.get(
            pk=context["snapshot_id"], page_id=variant.page_id
        )
        if (
            original_snapshot is None
            or not PriceObservation.objects.filter(
                pk=recorded.get("observation_id"),
                offer__variant=variant,
                snapshot=original_snapshot,
            ).exists()
            or snapshot_identity_evidence(original_snapshot.raw_data, variant.external_id)
            != snapshot_identity_evidence(current_snapshot.raw_data, variant.external_id)
        ):
            raise ValidationError("شواهد انتخاب‌شده تغییر کرده‌اند؛ دوباره بررسی کنید.")
        try:
            validate_mappings({"mappings": [proposal]}, permitted, variant)
        except (TypeError, ValueError, KeyError) as error:
            raise ValidationError("نگاشت پیشنهادی با شاهد خام و مشخصهٔ مقصد سازگار نیست.") from error

        category_map[normalized_label] = {
            "field": field,
            "source_label": proposal["label"],
            "review_id": task.pk,
            "source_variant_id": variant.pk,
            "snapshot_hash": recorded["content_hash"],
            "verified_snapshot_hash": context["content_hash"],
            "approved_at": timezone.now().isoformat(),
            "approved_by": actor.pk if actor else None,
        }
        source.config = config
        source.save(update_fields=["config"])
        return True
