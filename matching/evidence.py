"""Read immutable source evidence belonging to one exact variant revision."""

from catalog.models import PriceObservation
from catalog.profiles import authenticity_attributes, identity_key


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
    try:
        attrs = authenticity_attributes(
            {**common, **specific}, raw.get("title", ""), item.get("title", ""), model
        )
        key = identity_key(category, brand, model, attrs)
    except (KeyError, TypeError, ValueError):
        return None
    return item if key == variant.identity_hash else None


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
