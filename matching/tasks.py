from celery import shared_task


@shared_task
def match_pending_variants(
    limit=100, use_llm=False, variant_ids=None, include_reviewed=False, after_id=None
):
    from django.core.exceptions import ValidationError

    from catalog.models import RetailerVariant
    from matching.services import match_variant

    count = 0
    queryset = RetailerVariant.objects.filter(
        is_current=True,
        human_verified=False,
        product__isnull=True,
        status__in=("unmatched", "review") if include_reviewed else ("unmatched",),
    ).exclude(reviews__status="deferred")
    if variant_ids is not None:
        queryset = queryset.filter(pk__in=variant_ids)
    if after_id is not None:
        queryset = queryset.filter(pk__gt=max(0, int(after_id)))
    ids = list(queryset.order_by("pk").values_list("pk", flat=True)[: max(0, int(limit))])
    last_id = max(0, int(after_id or 0))
    for pk in ids:
        try:
            match_variant(RetailerVariant.objects.get(pk=pk), use_llm=False)
            count += 1
        except ValidationError:
            continue  # A concurrent revision or staff decision won the race.
        finally:
            last_id = pk
    report = {"processed": count, "selected": len(ids)}
    if after_id is not None:
        report["last_variant_id"] = last_id
    return report


@shared_task
def analyze_current_catalog(limit=0, after_id=0, category="", source_key=""):
    """Analyze the complete current live catalog, including already linked SKUs.

    Explicit, optional diagnostic only. It is not scheduled and never calls
    matching or changes a membership or review. Unchanged evidence reuses a
    cached result, and a provider rate limit ends this batch.
    """
    from django.core.exceptions import ValidationError

    from catalog.models import RetailerVariant
    from matching.llm import AdjudicationUnavailable, _configuration, extract_identity_evidence

    queryset = RetailerVariant.objects.filter(
        is_current=True,
        pk__gt=max(0, int(after_id)),
        page__source__enabled=True,
        page__source__store__is_active=True,
        page__source__store__is_demo=False,
    ).order_by("pk")
    if category:
        queryset = queryset.filter(category__slug=category)
    if source_key:
        queryset = queryset.filter(page__source__key=source_key)
    rows = queryset.values_list("pk", flat=True)
    if int(limit) > 0:
        rows = rows[: int(limit)]
    ids = list(rows)
    report = {
        "selected": len(ids),
        "processed": 0,
        "model_evaluated": 0,
        "verified_claims": 0,
        "without_verifiable_evidence": 0,
        "provider_errors": 0,
        "skipped_changed": 0,
        "last_variant_id": int(after_id),
        "remaining": len(ids),
        "status": "success",
    }
    if not ids:
        return report
    try:
        _configuration(free_only=True)
    except AdjudicationUnavailable as error:
        report["status"] = str(error)
        return report

    for pk in ids:
        variant = (
            RetailerVariant.objects.select_related("category", "page__source__store")
            .filter(pk=pk, is_current=True)
            .first()
        )
        if variant is None:
            report["skipped_changed"] += 1
        else:
            try:
                extracted, cache_key = extract_identity_evidence(variant, include_existing=True)
                if cache_key:
                    report["model_evaluated"] += 1
                    report["verified_claims"] += len((extracted or {}).get("fields", {}))
                else:
                    report["without_verifiable_evidence"] += 1
            except AdjudicationUnavailable as error:
                if str(error) == "llm_rate_limited":
                    report["status"] = "llm_rate_limited"
                    break
                report["provider_errors"] += 1
            except ValidationError:
                report["skipped_changed"] += 1
        report["processed"] += 1
        report["last_variant_id"] = pk
    report["remaining"] = len(ids) - report["processed"]
    if report["status"] == "success" and report["provider_errors"]:
        report["status"] = "partial"
    return report


@shared_task
def analyze_catalog_batches(
    limit=100,
    after_id=0,
    category="",
    source_key="",
    batch_size=None,
    max_requests=None,
    include_existing=False,
):
    from matching.catalog_llm_batch import analyze_batched_catalog

    return analyze_batched_catalog(
        limit=limit,
        after_id=after_id,
        category=category,
        source_key=source_key,
        batch_size=batch_size,
        max_requests=max_requests,
        include_existing=include_existing,
    )
