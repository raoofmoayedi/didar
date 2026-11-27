from celery import shared_task


@shared_task
def match_pending_variants(limit=100, use_llm=True, variant_ids=None, include_reviewed=False):
    from django.core.exceptions import ValidationError

    from catalog.models import ReviewTask, SourceVariant
    from matching.services import match_variant

    count = 0
    queryset = SourceVariant.objects.filter(
        is_current=True,
        human_verified=False,
        product__isnull=True,
        status__in=("unmatched", "review") if include_reviewed else ("unmatched",),
    ).exclude(reviews__status="deferred")
    if variant_ids is not None:
        queryset = queryset.filter(pk__in=variant_ids)
    ids = list(queryset.order_by("pk").values_list("pk", flat=True)[: max(0, int(limit))])
    for pk in ids:
        try:
            result = match_variant(SourceVariant.objects.get(pk=pk), use_llm=use_llm)
            if isinstance(result, ReviewTask) and "llm_rate_limited" in (
                result.evidence.get("llm_status"),
                result.evidence.get("llm_extraction_status"),
            ):
                use_llm = False  # Finish deterministic matching without repeated provider calls.
            count += 1
        except ValidationError:
            continue  # A concurrent revision or staff decision won the race.
    return {"processed": count, "selected": len(ids)}
