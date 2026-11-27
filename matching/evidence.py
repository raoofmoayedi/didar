"""Read immutable source evidence belonging to one exact variant revision."""

from catalog.models import PriceObservation
from catalog.profiles import (
    EXACT_CONTRACT,
    EXACT_FIELDS,
    authenticity_attributes,
    identity_key,
    normalize_attributes,
    normalize_brand,
    normalize_text,
)
from ingestion.identity_evidence import source_identity_attributes


def _snapshot_item(snapshot, variant):
    """A page may contain several SKUs; its newest snapshot is not SKU evidence."""
    if snapshot.page_id != variant.page_id or not isinstance(snapshot.raw_data, dict):
        return None
    raw = snapshot.raw_data
    items = raw.get("variants", [raw])
    if not isinstance(items, list):
        return None
    selected = [
        item
        for item in items
        if isinstance(item, dict)
        and str(item.get("external_id", "default")).strip() == variant.external_id
    ]
    if len(selected) != 1:
        return None
    item = selected[0]
    category = item.get("category", raw.get("category"))
    if category != variant.category.slug:
        return None
    common, specific = raw.get("attributes") or {}, item.get("attributes") or {}
    if not isinstance(common, dict) or not isinstance(specific, dict):
        return None
    model = item.get("model", raw.get("model", ""))
    brand = item.get("brand", raw.get("brand", ""))
    exact = item.get("_identity_contract") == EXACT_CONTRACT
    if exact != (variant.attributes.get("identity_contract") == EXACT_CONTRACT):
        return None
    try:
        attrs, evidence = source_identity_attributes(category, raw, item, enrich=exact)
        if exact and item.get("_identity_evidence") != evidence:
            return None
        key = identity_key(category, brand, model, attrs)
    except (KeyError, TypeError, ValueError):
        return None
    return item if key == variant.identity_hash else None


def selected_scope_gaps(variant, item):
    """Fields of a strict identity not certified by its selected source item.

    The caller supplies the already verified immutable snapshot item. Configured
    defaults, inherited ProductGroup properties and another SKU's claims never
    provide evidence for a generic source's exact membership.
    """
    if not isinstance(item, dict):
        return ["selected_item"]
    category = variant.category.slug
    try:
        attrs = normalize_attributes(category, variant.attributes)
    except (TypeError, ValueError, KeyError):
        return ["invalid_identity"]
    entity = item.get("_selected_entity")
    entity = entity if isinstance(entity, dict) and entity.get("source") else {}
    gaps = []
    if not entity.get("brand") or normalize_brand(entity["brand"]) != normalize_brand(
        variant.brand
    ):
        gaps.append("brand")
    if not entity.get("model") or normalize_text(entity["model"]) != normalize_text(variant.model):
        gaps.append("model")
    if entity.get("unresolved_options"):
        gaps.append("unresolved_options")
    evidence = item.get("_identity_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    for field in EXACT_FIELDS[category]:
        if field not in attrs:
            continue
        proof = evidence.get(field)
        if (
            not isinstance(proof, dict)
            or proof.get("status") != "observed"
            or proof.get("value") != attrs[field]
        ):
            gaps.append(field)
    return gaps


def evidence_snapshot_for_variant(variant):
    """Return a verified observation-linked snapshot, never another page revision.

    Snapshot content is deduplicated by ingestion. ``snapshot.fetched_at`` is the
    first capture of that content; ``observation.observed_at`` is the observation
    being shown. They must not be presented as interchangeable timestamps.
    A withdrawal can point to a page that no longer contains this SKU. In that
    case keep looking for its actual evidence, and report skipped links openly.
    """
    unavailable = {
        "snapshot": None,
        "observation": None,
        "item": None,
        "status": "mismatch",
        "skipped_count": 0,
    }
    try:
        actual_identity = identity_key(
            variant.category.slug,
            variant.brand,
            variant.model,
            authenticity_attributes(variant.attributes, variant.title, variant.model),
        )
    except (KeyError, TypeError, ValueError):
        return unavailable
    # Legacy/admin writes can leave a stale stored hash. Matching a snapshot to
    # that hash alone would present proof for a different current identity.
    if actual_identity != variant.identity_hash:
        return unavailable
    observations = (
        PriceObservation.objects.filter(offer__variant_id=variant.pk, snapshot__isnull=False)
        .select_related("snapshot")
        .order_by("-observed_at", "-pk")
    )
    skipped = 0
    # Stream every link so an older valid observation is not silently hidden
    # behind an arbitrary history cap; keep memory independent of history size.
    for observation in observations.iterator(chunk_size=100):
        item = _snapshot_item(observation.snapshot, variant)
        if item is not None:
            return {
                "snapshot": observation.snapshot,
                "observation": observation,
                "item": item,
                "status": "linked",
                "skipped_count": skipped,
            }
        skipped += 1
    return {
        "snapshot": None,
        "observation": None,
        "item": None,
        "status": "mismatch" if skipped else "missing",
        "skipped_count": skipped,
    }


def source_evidence_context(variant, linked=None):
    """Serializable audit identity for the evidence actually shown to an operator.

    Presentation callers pass their already selected link. Requerying here could
    sign a newer observation arriving between rendering the evidence and creating
    its form token, allowing approval of evidence the operator never saw.
    """
    if linked is None:
        linked = evidence_snapshot_for_variant(variant)
    context = {
        "status": linked["status"],
        "variant_id": variant.pk,
        "revision": variant.revision,
        "identity_hash": variant.identity_hash,
        "page_id": variant.page_id,
        "source_url": variant.page.url,
        "snapshot_id": None,
        "content_hash": None,
        "parser_version": None,
        "fetched_at": None,
        "observation_id": None,
        "observed_at": None,
    }
    snapshot, observation = linked["snapshot"], linked["observation"]
    if snapshot is not None:
        context.update(
            snapshot_id=snapshot.pk,
            content_hash=snapshot.content_hash,
            parser_version=snapshot.parser_version,
            fetched_at=snapshot.fetched_at.isoformat(),
            observation_id=observation.pk,
            observed_at=observation.observed_at.isoformat(),
        )
    return context
