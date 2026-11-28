from celery import shared_task


@shared_task
def match_pending_variants(
    limit=100, use_llm=True, variant_ids=None, include_reviewed=False, after_id=None
):
    from django.core.exceptions import ValidationError

    from catalog.models import SourceVariant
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
    if after_id is not None:
        queryset = queryset.filter(pk__gt=max(0, int(after_id)))
    ids = list(queryset.order_by("pk").values_list("pk", flat=True)[: max(0, int(limit))])
    last_id = max(0, int(after_id or 0))
    retry_after_id = None
    for pk in ids:
        try:
            result = match_variant(SourceVariant.objects.get(pk=pk), use_llm=use_llm)
            evidence = getattr(result, "evidence", {})
            if _rate_limited(evidence):
                if retry_after_id is None:
                    retry_after_id = last_id
                use_llm = False  # Finish deterministic matching without repeated provider calls.
            count += 1
        except ValidationError:
            continue  # A concurrent revision or staff decision won the race.
        finally:
            last_id = pk
    report = {"processed": count, "selected": len(ids)}
    if after_id is not None:
        report["last_variant_id"] = last_id
        if retry_after_id is not None:
            report["llm_retry_after_id"] = retry_after_id
    return report


def _rate_limited(evidence):
    return "llm_rate_limited" in (
        evidence.get("llm_status"),
        evidence.get("llm_extraction_status"),
        evidence.get("llm_label_mapping_status"),
    )


@shared_task
def analyze_current_catalog(limit=0, after_id=0, category="", source_key=""):
    """Analyze the complete current live catalog, including already linked SKUs.

    Pending records use the ordinary evidence-bound matching path. Linked or
    deferred records receive a separate model analysis in the existing cache;
    their memberships and human decisions are preserved. Unchanged evidence
    reuses a cached result, and a free-provider rate limit ends this batch.
    """
    from django.core.exceptions import ValidationError

    from catalog.models import SourceVariant
    from matching.llm import AdjudicationUnavailable, _configuration, extract_identity_evidence
    from matching.services import match_variant

    queryset = SourceVariant.objects.filter(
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
            SourceVariant.objects.select_related("category", "page__source__store")
            .filter(pk=pk, is_current=True)
            .first()
        )
        if variant is None:
            report["skipped_changed"] += 1
        else:
            try:
                evidence = {}
                if (
                    not variant.product_id
                    and not variant.human_verified
                    and variant.status in {"unmatched", "review"}
                    and not variant.reviews.filter(status="deferred").exists()
                ):
                    result = match_variant(variant, use_llm=True, full_llm_analysis=True)
                    evidence = getattr(result, "evidence", {})
                if _rate_limited(evidence):
                    report["status"] = "llm_rate_limited"
                    break
                extracted = evidence.get("llm_extracted_evidence")
                cache_key = evidence.get("llm_extraction_cache_key")
                # A peer may already have been linked by an earlier decision,
                # or a deterministic review may have preceded model analysis.
                if extracted is None and not evidence.get("llm_extraction_status"):
                    extracted, cache_key = extract_identity_evidence(variant, include_existing=True)
                if cache_key:
                    report["model_evaluated"] += 1
                    report["verified_claims"] += len((extracted or {}).get("fields", {}))
                elif evidence.get("llm_extraction_status") not in (
                    None,
                    "llm_no_verifiable_claims",
                ):
                    report["provider_errors"] += 1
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
