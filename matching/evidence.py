"""Read immutable source evidence belonging to one exact variant revision."""

from catalog.colors import normalize_color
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
from ingestion.identity_evidence import (
    PUBLIC_IDENTITY_SCOPE,
    property_claims,
    source_identity_attributes,
    title_claims,
)


def _legacy_color_scope(variant, item, record):
    """Recover only older, explicitly color-only option scopes.

    A missing selected-entity marker is not itself evidence. The saved model
    claim, identical per-option attributes and explicit color observations must
    independently confirm the parent describes this exact device.
    """
    if not isinstance(record, dict) or variant.page.source.adapter not in {"farnaa", "technolife"}:
        return False
    if record.get("_identity_source_scope") != PUBLIC_IDENTITY_SCOPE or not record.get(
        "_variants_complete"
    ):
        return False
    retailer = record.get("_retailer_evidence") or {}
    model = (retailer.get("field_evidence") or {}).get("model") or {}
    provenance = variant.attributes.get("source_identity") or {}
    if (
        retailer.get("shared_color_entity") is False
        or model.get("status") != "observed"
        or normalize_text(model.get("value")) != normalize_text(variant.model)
        or normalize_brand(record.get("brand")) != normalize_brand(variant.brand)
        or normalize_text(record.get("model")) != normalize_text(variant.model)
        or normalize_text(record.get("title")) != normalize_text(variant.title)
        or provenance.get("adapter") != variant.page.source.adapter
        or provenance.get("version") != 1
        or not retailer.get("model")
        or normalize_text(provenance.get("model_raw")) != normalize_text(retailer["model"])
    ):
        return False
    variants = record.get("variants")
    if not isinstance(variants, list) or len(variants) < 2:
        return False
    evidence = item.get("_identity_evidence") or {}
    fields = EXACT_FIELDS[variant.category.slug]

    def facts(option):
        proofs = option.get("_identity_evidence") or {}
        return {
            key: proof.get("value")
            for key, proof in proofs.items()
            if key in fields and isinstance(proof, dict) and proof.get("status") == "observed"
        }

    selected = facts(item)
    if not evidence or not selected:
        return False
    for option in variants:
        if not isinstance(option, dict) or option.get("external_id") == "unavailable":
            return False
        entity = option.get("_selected_entity") or {}
        color = option.get("_color_evidence") or {}
        if (
            entity.get("unresolved_options")
            or normalize_brand(option.get("brand", record["brand"]))
            != normalize_brand(variant.brand)
            or normalize_text(option.get("model", record["model"])) != normalize_text(variant.model)
            or option.get("attributes")
            or color.get("status") != "observed"
            or not normalize_color(color.get("value"))
            or normalize_color(option.get("color")) != normalize_color(color["value"])
            or not any(
                observation.get("source")
                in {"variants.ProductOption", "seller_items_component.color"}
                and normalize_color(observation.get("normalized"))
                == normalize_color(color["value"])
                for observation in color.get("observations", [])
                if isinstance(observation, dict)
            )
            or facts(option) != selected
        ):
            return False
    return True


def _saved_title_fact(variant, item, record, field, value):
    """Recover omitted evidence from the exact selected item, not another SKU."""
    category = variant.category.slug
    if field not in EXACT_FIELDS[category] or not isinstance(record, dict):
        return False
    entity = item.get("_selected_entity") or {}
    title = item.get("title", record.get("title"))
    if (
        not entity.get("source")
        or entity.get("unresolved_options")
        or normalize_brand(entity.get("brand")) != normalize_brand(variant.brand)
        or normalize_text(entity.get("model")) != normalize_text(variant.model)
        or not title
        or normalize_text(title) != normalize_text(variant.title)
    ):
        return False
    claims = title_claims(category, title, "selected.saved_title")
    claims.extend(
        property_claims(
            item.get("_selected_properties"), "selected.saved_properties", category=category
        )
    )
    retailer = record.get("_retailer_evidence") or {}
    proof = (retailer.get("field_evidence") or {}).get(field) or {}
    # Page-wide technical facts are usable only when this exact product is
    # established as a singleton or the parser verified color-only options.
    variants = record.get("variants", [record])
    if not isinstance(variants, list):
        return False
    option_specific = {
        "gtin",
        "part_number",
        "registration",
        "activation",
        "package",
        "package_signature",
        "pack_count",
        "colorway",
        "size",
        "size_range",
        "measurements",
    }
    parent_scope = len(variants) == 1 or (
        record.get("_variants_complete") is True
        and retailer.get("shared_color_entity") is True
        and entity.get("scope") == "product_color_options"
        and field not in option_specific
    )
    if parent_scope:
        if proof.get("status") in {"conflict", "ambiguous"}:
            return False
        if proof.get("status") == "observed" and any(
            isinstance(observation, dict)
            and observation.get("source")
            and observation.get("raw") is not None
            for observation in proof.get("observations", [])
        ):
            claims.append({"field": field, "value": proof.get("value")})
        claims.extend(
            property_claims(
                retailer.get("properties"), "retailer.saved_properties", category=category
            )
        )
    observed = []
    for claim in claims:
        if claim.get("field") != field:
            continue
        try:
            normalized = normalize_attributes(
                category,
                {field: claim.get("value"), "identity_contract": EXACT_CONTRACT},
            ).get(field)
        except (TypeError, ValueError):
            continue
        if normalized is not None:
            observed.append(normalized)
    return bool(observed) and all(observed_value == value for observed_value in observed)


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


def selected_scope_gaps(variant, item, record=None):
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
    recovered = not entity and _legacy_color_scope(variant, item, record)
    gaps = []
    if not recovered and (
        not entity.get("brand")
        or normalize_brand(entity["brand"]) != normalize_brand(variant.brand)
    ):
        gaps.append("brand")
    if not recovered and (
        not entity.get("model") or normalize_text(entity["model"]) != normalize_text(variant.model)
    ):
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
            if (
                not proof or (isinstance(proof, dict) and proof.get("status") == "missing")
            ) and _saved_title_fact(variant, item, record, field, attrs[field]):
                continue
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
    # The repair command preloads one latest, observation-linked snapshot per
    # offer. If the newest evidence is not for this revision, use the original
    # full-history validation rather than selecting an older record by guess.
    prefetched = getattr(variant, "_repair_offers", None)
    if prefetched is not None:
        candidates = [
            observation
            for offer in prefetched
            for observation in getattr(offer, "_repair_latest_evidence", ())
        ]
        if not candidates:
            return {**unavailable, "status": "missing"}
        newest = max(candidates, key=lambda row: (row.observed_at, row.pk))
        if item := _snapshot_item(newest.snapshot, variant):
            return {
                "snapshot": newest.snapshot,
                "observation": newest,
                "item": item,
                "status": "linked",
                "skipped_count": 0,
            }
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
