"""Evidence-bound cataloging of exact, orderable variants from independent sources."""

from difflib import SequenceMatcher

from django.core.exceptions import ValidationError
from django.db import transaction

from catalog.colors import normalize_color
from catalog.exact_identity import EXACT_CONTRACT, strict_identity
from catalog.models import BaseProduct, SourceVariant
from catalog.profiles import UNKNOWN, normalize_brand, normalize_text
from matching.evidence import (
    evidence_snapshot_for_variant,
    selected_scope_gaps,
    source_evidence_context,
)
from matching.features import hard_conflicts, retrieve_candidates
from matching.llm import (
    AdjudicationUnavailable,
    adjudicate,
    extract_identity_evidence,
    suggest_identity_label_mappings,
)

PUBLIC_ADAPTERS = {"technolife", "farnaa", "phone-jsonld", "jsonld", "clothing"}
TRUSTED_CATALOG_ADAPTERS = {"technolife", "farnaa", "phone-jsonld"}


def exact_identity_for(entity):
    return strict_identity(entity.category.slug, entity.brand, entity.model, entity.attributes)


def _source_proof(variant):
    """A matching key must describe the exact observed SKU, not another page option."""
    source = variant.page.source
    if source.adapter not in PUBLIC_ADAPTERS or not source.enabled or not source.store.is_active:
        return None
    linked = evidence_snapshot_for_variant(variant)
    if linked["status"] != "linked":
        return None
    provenance = variant.attributes.get("source_identity")
    trusted = bool(
        source.adapter in TRUSTED_CATALOG_ADAPTERS
        and source.config.get("allow_structured_identity") is True
        and isinstance(provenance, dict)
        and provenance.get("adapter") == source.adapter
        and provenance.get("version") == 1
    )
    item = linked["item"]
    marked = bool(
        variant.attributes.get("identity_contract") == EXACT_CONTRACT
        and isinstance(item, dict)
        and item.get("_identity_evidence")
        and not selected_scope_gaps(variant, item)
    )
    if not (trusted or marked):
        return None
    return {**source_evidence_context(variant, linked=linked), "trusted_source": trusted}


def _candidate_rows(variant, identity):
    return (
        SourceVariant.objects.filter(
            category_id=variant.category_id,
            brand__iexact=identity.brand,
            model__iexact=identity.model,
            is_current=True,
            human_verified=False,
            product__isnull=True,
            status__in=("unmatched", "review"),
            page__source__enabled=True,
            page__source__store__is_active=True,
            page__source__store__is_demo=False,
        )
        .select_related("category", "page__source__store")
        .order_by("pk")
    )


def _exact_peers(variant, identity):
    peers = []
    for peer in _candidate_rows(variant, identity)[:2000]:
        if exact_identity_for(peer).key == identity.key and _source_proof(peer):
            peers.append(peer.pk)
    return peers


def _catalog_candidates(variant, identity):
    """Find exact canonical products, including complete legacy records needing review."""
    products = BaseProduct.objects.filter(
        category_id=variant.category_id,
        brand__iexact=identity.brand,
        model__iexact=identity.model,
        is_active=True,
        is_demo=False,
    ).select_related("category")
    matches = []
    for product in products:
        if exact_identity_for(product).key == identity.key:
            matches.append(product)
            continue
        if identity.category == "clothing":
            # A historical color spelling can identify the same option. Keep
            # the recorded key immutable and route that candidate for review.
            attributes = {
                **product.attributes,
                "colorway": normalize_color(product.attributes.get("colorway")),
            }
            equivalent = strict_identity(
                product.category.slug, product.brand, product.model, attributes
            )
            if equivalent.eligible and equivalent.key == identity.key:
                matches.append(product)
    return matches


def _source_review_candidates(variant):
    """Retrieve plausible unmerged variants across sellers for human/LLM review."""
    brand, model = normalize_brand(variant.brand), normalize_text(variant.model)
    if brand in UNKNOWN or model in UNKNOWN:
        return []
    rows = (
        SourceVariant.objects.filter(
            category_id=variant.category_id,
            brand__iexact=brand,
            is_current=True,
            page__source__enabled=True,
            page__source__store__is_active=True,
            page__source__store__is_demo=False,
        )
        .exclude(page__source__store_id=variant.page.source.store_id)
        .exclude(status="rejected")
        .select_related("category", "page__source__store")
        .order_by("pk")[:500]
    )
    ranked = []
    for candidate in rows:
        try:
            conflicts = hard_conflicts(variant, candidate)
        except (TypeError, ValueError):
            continue
        if set(conflicts) - {"model"}:
            continue
        similarity = SequenceMatcher(None, model, normalize_text(candidate.model)).ratio()
        if similarity >= 0.75:
            ranked.append((similarity, candidate))
    ranked.sort(key=lambda item: (-item[0], item[1].pk))
    return [item[1] for item in ranked[:8]]


def _extract_live_identity(variant, identity, evidence, *, full=False):
    """Ask only about missing facts unless an explicit full audit was requested."""
    try:
        if full:
            result, cache_key = extract_identity_evidence(variant, include_existing=True)
        else:
            result, cache_key = extract_identity_evidence(
                variant, missing_fields=list(identity.missing)
            )
        evidence["llm_extracted_evidence"] = result
        evidence["llm_extraction_status"] = (
            "llm_complete" if cache_key is not None else "llm_no_verifiable_claims"
        )
        if cache_key is not None:
            evidence["llm_extraction_cache_key"] = cache_key
    except AdjudicationUnavailable as error:
        evidence["llm_extraction_status"] = str(error)


def _model_suggestion(variant, identity, evidence, use_llm):
    if not use_llm or evidence.get("llm_extraction_status") == "llm_rate_limited":
        return None
    if identity.missing:
        extracted = set(evidence.get("llm_extracted_evidence", {}).get("fields", {}))
        remaining = set(identity.missing) - extracted
        if extracted & {"article_number", "style_code", "part_number", "gtin"}:
            remaining.discard("article_identifier")
        if extracted & {"size_range", "measurements"}:
            remaining.discard("free_size_evidence")
        if remaining:
            try:
                result, cache_key = suggest_identity_label_mappings(variant, sorted(remaining))
                if result.get("mappings"):
                    evidence["llm_label_mappings"] = result
                    evidence["llm_label_mapping_cache_key"] = cache_key
            except AdjudicationUnavailable as error:
                evidence["llm_label_mapping_status"] = str(error)
                if str(error) == "llm_rate_limited":
                    # The batch worker already uses this common signal to stop
                    # subsequent provider calls after a free-route limit.
                    evidence["llm_status"] = str(error)
                    return None
    # A model may identify a likely candidate for review, never authorize a merge.
    candidates = []
    for candidate in retrieve_candidates(variant, limit=8):
        try:
            if not candidate.is_demo and not hard_conflicts(variant, candidate):
                candidates.append(candidate)
        except (TypeError, ValueError):
            continue
    if not candidates:
        source_candidates = _source_review_candidates(variant)
        if source_candidates:
            evidence["source_variant_candidates"] = [
                {"variant_id": row.pk, "title": row.title, "store_id": row.page.source.store_id}
                for row in source_candidates
            ]
            try:
                result, cache_key = adjudicate(variant, source_candidates)
                evidence.update(llm_source_adjudication=result, llm_source_cache_key=cache_key)
            except AdjudicationUnavailable as error:
                evidence["llm_status"] = str(error)
        return None
    try:
        result, cache_key = adjudicate(variant, candidates)
        evidence.update(llm=result, llm_cache_key=cache_key)
        if result["decision"] == "match":
            return next(p for p in candidates if p.pk == result["candidate_id"])
    except AdjudicationUnavailable as error:
        evidence["llm_status"] = str(error)
    return candidates[0]


def match_exact_live(variant, expected, *, use_llm=True, full_llm_analysis=False):
    from matching.services import _review

    identity = exact_identity_for(variant)
    evidence = {
        "policy": EXACT_CONTRACT,
        "missing": list(identity.missing),
        "errors": list(identity.errors),
        "exact_key": identity.key,
    }
    # Ordinary crawling does not audit already known facts. Complete exact
    # identities take the deterministic route without any provider request.
    # Full analysis remains available only to explicit catalog audit callers.
    if use_llm and (full_llm_analysis or identity.missing):
        _extract_live_identity(variant, identity, evidence, full=full_llm_analysis)
    if not identity.eligible:
        suggested = _model_suggestion(variant, identity, evidence, use_llm)
        return _review(
            variant, "exact_identity_incomplete", evidence, suggested=suggested, expected=expected
        )
    proof = _source_proof(variant)
    if proof is None:
        suggested = _model_suggestion(variant, identity, evidence, use_llm)
        return _review(
            variant,
            "exact_source_evidence_missing",
            evidence,
            suggested=suggested,
            expected=expected,
        )
    evidence["source_evidence"] = proof
    peers = _exact_peers(variant, identity)
    products = _catalog_candidates(variant, identity)
    if len(products) > 1 or any(
        p.identity_key != identity.key or p.attributes.get("identity_contract") != EXACT_CONTRACT
        for p in products
    ):
        evidence["candidate_ids"] = [p.pk for p in products]
        return _review(
            variant,
            "exact_canonical_reverification",
            evidence,
            suggested=products[0] if len(products) == 1 else None,
            expected=expected,
        )
    if not products and not proof["trusted_source"] and len(peers) < 2 and use_llm:
        _model_suggestion(variant, identity, evidence, use_llm)
    return _commit_exact_group(variant, identity, peers, products, expected, evidence)


def _commit_exact_group(variant, identity, peer_ids, products, expected, evidence):
    from matching.services import (
        _catalog_product,
        _latest_human_record,
        _record,
        _review,
        _signature,
        _validate_pair,
    )

    # All contenders lock the same sorted row IDs before the canonical row.
    ids = sorted({variant.pk, *peer_ids})
    with transaction.atomic():
        locked_rows = list(
            SourceVariant.objects.select_for_update(of=("self",))
            .filter(pk__in=ids)
            .select_related("category", "page__source__store")
            .order_by("pk")
        )
        locked = next(row for row in locked_rows if row.pk == variant.pk)
        if locked.human_verified:
            return _latest_human_record(locked)
        if not locked.is_current or _signature(locked) != expected:
            raise ValidationError("Source variant changed during exact matching.")
        if exact_identity_for(locked).key != identity.key or not _source_proof(locked):
            raise ValidationError("Exact source evidence changed during matching.")

        members, member_proofs = [], {}
        for row in locked_rows:
            if (
                not row.is_current
                or row.human_verified
                or row.product_id
                or row.status not in {"unmatched", "review"}
                or row.reviews.filter(status="deferred").exists()
                or exact_identity_for(row).key != identity.key
            ):
                continue
            row_proof = _source_proof(row)
            if row_proof is not None:
                members.append(row)
                member_proofs[row.pk] = row_proof

        if locked.pk not in member_proofs:
            return _review(locked, "exact_source_evidence_missing", evidence, expected=expected)
        stores = {row.page.source.store_id for row in members}
        evidence["exact_peer_ids"] = [row.pk for row in members]
        evidence["independent_store_count"] = len(stores)
        existing = (
            BaseProduct.objects.select_for_update(of=("self",))
            .filter(identity_key=identity.key)
            .select_related("category")
            .first()
        )
        if existing is None and products:
            return _review(locked, "exact_canonical_reverification", evidence, expected=expected)
        if existing is None and len(stores) < 2 and not member_proofs[locked.pk]["trusted_source"]:
            return _review(locked, "exact_peer_required", evidence, expected=expected)

        if existing is None:
            attrs = {
                k: v
                for k, v in identity.attributes.items()
                if k not in {"source_identity", "color", "warranty", "condition", "shipping"}
            }
            product, created = _catalog_product(
                locked, identity.brand, identity.model, attrs, identity.key
            )
        else:
            product, created = existing, False

        # Never accept an inactive, synthetic or legacy/inconsistent canonical or
        # a partially observed member as a bridge between exact variants.
        if (
            not product.is_active
            or product.is_demo
            or product.attributes.get("identity_contract") != EXACT_CONTRACT
            or exact_identity_for(product).key != identity.key
            or any(
                exact_identity_for(member).key != identity.key
                for member in product.variants.filter(is_current=True).select_related("category")
            )
        ):
            if created:
                raise ValidationError("New exact canonical has inconsistent identity.")
            return _review(locked, "exact_canonical_conflict", evidence, expected=expected)

        # Validate everyone before writing any membership, so the cohort is atomic.
        for member in members:
            _validate_pair(member, product)
        decisions = {}
        for index, member in enumerate(members):
            member_evidence = {**evidence, "source_evidence": member_proofs[member.pk]}
            if member.pk != locked.pk:
                # A peer can be cataloged atomically by exact evidence, but an
                # audit quote from the initiating SKU is not that peer's quote.
                member_evidence = {
                    key: value
                    for key, value in member_evidence.items()
                    if not key.startswith("llm") and key != "source_variant_candidates"
                }
                if "llm_extraction_status" in evidence:
                    member_evidence["llm_extraction_status"] = "llm_not_initiating_variant"
            decisions[member.pk] = _record(
                member,
                product,
                method="catalog",
                decision="create" if created and index == 0 else "match",
                reason="exact_source_identity",
                human=False,
                evidence=member_evidence,
                version=EXACT_CONTRACT,
            )
        return decisions[locked.pk]
