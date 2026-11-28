"""Inspect recorded source facts without calling an adjudication provider.

These are review aids for historical revisions, not mutations of their identity
hash or membership. New crawls materialize selected claims in ingestion.
"""

import json
from collections import defaultdict

from matching.llm_evidence import _text_options, extraction_payload, validate_claims
from matching.llm_label_mapping import label_mapping_payload


def recovery_candidates(variant, missing_fields):
    requested_fields = set(missing_fields)
    if "package" in requested_fields:
        requested_fields.update(("package_signature", "gtin"))
        if variant.category.slug == "clothing":
            requested_fields.update(("article_number", "style_code", "part_number", "pack_count"))
    payload, permitted, source = extraction_payload(variant, sorted(requested_fields))
    if not payload:
        return {"fields": {}, "claims": [], "source": source}
    blocks = payload.get("selected_text", [])
    requested = payload["missing_fields"]
    text_options, disputed = _text_options(variant, blocks, requested, permitted)
    by_field = defaultdict(list)
    for claim in (*permitted.values(), *text_options.values()):
        if claim["field"] not in disputed:
            by_field[claim["field"]].append(claim)
    claims = [
        options[0]
        for field, options in sorted(by_field.items())
        if len({json.dumps(claim["value"], sort_keys=True) for claim in options}) == 1
    ]
    try:
        validated = validate_claims(
            {"claims": claims},
            permitted,
            variant=variant,
            selected_text=blocks,
            missing_fields=requested,
        )["claims"]
    except ValueError:
        # Individually valid observations can still disagree as a whole.
        return {"fields": {}, "claims": [], "source": source, "status": "conflict"}
    return {
        "fields": {claim["field"]: claim["value"] for claim in validated},
        "claims": validated,
        "source": source,
    }


def label_mapping_candidates(variant, missing_fields):
    _, permitted, source = label_mapping_payload(variant, list(missing_fields))
    # A value fitting a field's type does not establish the meaning of an
    # unfamiliar label. A reviewer must approve that source-specific mapping.
    return {"mappings": list(permitted.values()), "source": source}
