from celery import shared_task


@shared_task
def match_pending_variants(limit=100, use_llm=True, variant_ids=None):
    from django.core.exceptions import ValidationError

    from catalog.models import SourceVariant
    from matching.services import match_variant

    count = 0
    queryset = SourceVariant.objects.filter(
        is_current=True, human_verified=False, product__isnull=True, status="unmatched"
    )
    if variant_ids is not None:
        queryset = queryset.filter(pk__in=variant_ids)
    ids = list(queryset.order_by("pk").values_list("pk", flat=True)[: max(0, int(limit))])
    for pk in ids:
        try:
            match_variant(SourceVariant.objects.get(pk=pk), use_llm=use_llm)
            count += 1
        except ValidationError:
            continue  # A concurrent revision or staff decision won the race.
    return {"processed": count, "selected": len(ids)}
