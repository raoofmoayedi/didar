"""Semantic suggestions for unknown labels in one immutable selected SKU."""

from collections import defaultdict

from catalog.exact_identity import strict_identity
from catalog.profiles import EXACT_FIELDS, UNKNOWN, normalize_attributes, normalize_text
from ingestion.approved_identity_mapping import (
    approved_mapping_field,
    normalize_source_label,
    normalized_mapped_claim,
    recognized_identity_label,
)
from matching.evidence import evidence_snapshot_for_variant, source_evidence_context
from matching.llm_evidence import (
    _disputed_fields,
    _pointer,
    _project_identity,
    _quote,
    _scopes,
    _valid_exact_claim,
)

MAX_MAPPING_ROWS = 20
MAX_MAPPING_QUOTE = 800


def _requested_fields(variant, missing_fields, selected_scope):
    category = variant.category.slug
    allowed = set(EXACT_FIELDS.get(category, ()))
    missing = set(missing_fields)
    requested = allowed & missing
    if "article_identifier" in missing:
        requested.update(allowed & {"article_number", "style_code", "part_number", "gtin"})
    if "free_size_evidence" in missing:
        requested.update(allowed & {"size_range", "measurements"})
    attrs = normalize_attributes(category, variant.attributes)
    conflicts = attrs.get("identity_conflicts", [])
    if not isinstance(conflicts, list):
        return set()
    return requested - set(attrs) - set(conflicts) - _disputed_fields([selected_scope])


def label_mapping_payload(variant, missing_fields):
    """Prepare bounded unknown-property rows and independently valid value options.

    The model supplies the semantic relationship between an unfamiliar *label*
    and one allowed identity field. Value normalization remains deterministic.
    No sibling or parent property rows enter this proposal.
    """
    linked = evidence_snapshot_for_variant(variant)
    source = source_evidence_context(variant, linked)
    if not variant.is_current or linked["status"] != "linked":
        return {}, {}, source
    snapshot = linked["snapshot"]
    prefix, item = _scopes(snapshot.raw_data, variant)[0]
    if item != linked["item"]:
        return {}, {}, source
    selected_entity = item.get("_selected_entity")
    if isinstance(selected_entity, dict) and selected_entity.get("unresolved_options"):
        return {}, {}, source
    rows = item.get("_selected_properties")
    if not isinstance(rows, list):
        return {}, {}, source
    category = variant.category.slug
    requested = _requested_fields(variant, missing_fields, (prefix, item))
    if not requested:
        return {}, {}, source

    merchant = variant.page.source
    candidates, quotes_by_label = [], defaultdict(set)
    for index, row in enumerate(rows[:160]):
        if not isinstance(row, dict):
            continue
        label = row.get("raw_label", row.get("label"))
        raw = row.get("value")
        observation_source = row.get("source")
        if (
            not isinstance(label, str)
            or len(label) > 160
            or not isinstance(observation_source, str)
            or not observation_source.strip()
            or len(observation_source) > 300
        ):
            continue
        normalized_label = normalize_source_label(label)
        if (
            not normalized_label
            or normalize_source_label(row.get("label")) != normalized_label
            or recognized_identity_label(category, label)
            or approved_mapping_field(merchant.config, category, label)
        ):
            continue
        quote = _quote(raw)
        if not quote.strip() or len(quote) > MAX_MAPPING_QUOTE or normalize_text(quote) in UNKNOWN:
            continue
        quotes_by_label[normalized_label].add(quote)
        candidates.append((index, label, normalized_label, raw, quote, observation_source))

    baseline = strict_identity(category, variant.brand, variant.model, variant.attributes)
    permitted, payload_rows, seen = {}, [], set()
    for index, label, normalized_label, raw, quote, observation_source in candidates:
        if normalized_label in seen or len(quotes_by_label[normalized_label]) != 1:
            continue
        path = _pointer(prefix, "_selected_properties", index, "value")
        options = []
        for field in sorted(requested):
            claim = normalized_mapped_claim(category, label, raw, field, observation_source)
            if not claim:
                continue
            value = claim.get("value")
            if value is None or type(value) not in {str, int, float, bool}:
                continue
            if not _valid_exact_claim(variant, field, value, baseline):
                continue
            expected = {
                "label": label,
                "field": field,
                "source_path": path,
                "quote": quote,
                "value": value,
            }
            permitted[(path, field)] = expected
            options.append({"field": field, "value": value})
        if options:
            seen.add(normalized_label)
            payload_rows.append(
                {"label": label, "source_path": path, "quote": quote, "compatible_fields": options}
            )
            if len(payload_rows) >= MAX_MAPPING_ROWS:
                break

    payload = {
        "category": category,
        "source_key": merchant.key,
        "variant_id": variant.pk,
        "revision": variant.revision,
        "identity_hash": variant.identity_hash,
        "snapshot_content_hash": snapshot.content_hash,
        "missing_fields": sorted(requested),
        "unknown_properties": payload_rows,
    }
    return payload, permitted, source


def validate_mappings(result, permitted, variant):
    """Reject hallucinated fields, quotations, paths, values and conflicting choices."""
    if (
        not isinstance(result, dict)
        or set(result) != {"mappings"}
        or not isinstance(result["mappings"], list)
        or len(result["mappings"]) > MAX_MAPPING_ROWS
    ):
        raise ValueError("LLM label mapping requires a bounded mappings list.")
    mappings, paths, fields = [], set(), set()
    for proposal in result["mappings"]:
        if not isinstance(proposal, dict) or set(proposal) != {
            "label",
            "field",
            "source_path",
            "quote",
            "value",
        }:
            raise ValueError("Invalid LLM label mapping proposal.")
        field, path = proposal["field"], proposal["source_path"]
        if (
            not isinstance(field, str)
            or not isinstance(path, str)
            or path in paths
            or field in fields
        ):
            raise ValueError("Duplicate or invalid LLM label mapping.")
        expected = permitted.get((path, field))
        if (
            expected is None
            or type(proposal["value"]) is not type(expected["value"])
            or proposal != expected
        ):
            raise ValueError("LLM label mapping does not match selected source evidence.")
        mappings.append(expected)
        paths.add(path)
        fields.add(field)
    baseline = strict_identity(
        variant.category.slug, variant.brand, variant.model, variant.attributes
    )
    projected = _project_identity(
        variant, {mapping["field"]: mapping["value"] for mapping in mappings}
    )
    if set(projected.errors) - set(baseline.errors):
        raise ValueError("Proposed mappings have incompatible identity values.")
    return {"mappings": mappings}
