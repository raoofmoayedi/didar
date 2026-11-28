"""Extract explicit facts from the selected variant's recorded public evidence.

No model, network request, or guessed default is required. Materialize the
claims at ingestion time; historical snapshots keep their original facts.
"""

import json
import re
from functools import lru_cache

from catalog.comparison_identity import normalize_package_signature
from catalog.profiles import (
    ALIASES,
    EXACT_CONTRACT,
    EXACT_FIELDS,
    LABELS,
    normalize_attributes,
    normalize_text,
)
from ingestion.approved_identity_mapping import approved_identity_claims
from ingestion.digital_evidence import digital_text_claims
from ingestion.identity_evidence import (
    PROPERTY_LABELS,
    description_claims,
    labelled_text_rows,
    property_claims,
)

_UNCERTAIN = re.compile(
    r"(?<!\w)(?:اگر|یا|در صورت|در صورتی|ممکن است|قابل انتخاب|بسته به|برخی نسخه ها|"
    r"نسخه های دیگر|سایر مدل ها|مقایسه با|if|or|may|might|optional|depending on|"
    r"other models|other versions|available in|choose|should|must)(?!\w)"
)
_PRODUCT_REFERENCE = re.compile(
    r"^(?:this (?:product|device|phone|tablet|laptop|item)|این (?:محصول|دستگاه|گوشی|تبلت|لپ تاپ|مدل|کالا))\b"
)
_NEGATIVE = re.compile(r"(?<!\w)(?:نیست|نباشد|not|cannot)(?!\w)")


@lru_cache(maxsize=128)
def _labels(field):
    return {
        normalize_text(label)
        for label in (
            field,
            LABELS.get(field, ""),
            *PROPERTY_LABELS.get(field, ()),
            *(alias for alias, target in ALIASES.items() if target == field),
        )
        if label
    }


def _text_claims(category, block):
    text, source = block.get("text"), block.get("source")
    if not isinstance(text, str) or not isinstance(source, str) or not source or len(source) > 300:
        return []
    if not text.strip() or len(text) > 12000:
        return []
    claims = []
    for quote in re.split(r"[\r\n؛;]+|(?<=[.!؟?])\s+", text):
        quote = quote.strip()
        if not 0 < len(quote) <= 800:
            continue
        normalized = normalize_text(quote).rstrip(".!؟?")
        if _UNCERTAIN.search(normalized):
            continue
        if _NEGATIVE.search(normalized):
            # Typed service-status parsers understand an explicit negative
            # registry/activation assertion. A generic negative numerical
            # sentence, on the other hand, cannot establish a positive value.
            if _PRODUCT_REFERENCE.search(normalized):
                claims.extend(
                    {
                        "field": claim["field"],
                        "value": claim.get("value", claim.get("raw")),
                        "raw": quote,
                        "source": source,
                    }
                    for claim in digital_text_claims(category, quote, source)
                    if claim["field"] in {"registration", "activation"}
                )
            continue
        # A whole observed sentence/line must assert a named field.
        observed = description_claims(category, quote.rstrip(".!؟?"), source)
        for field in EXACT_FIELDS[category]:
            for label in sorted(_labels(field), key=len, reverse=True):
                matched = re.fullmatch(
                    rf"{re.escape(label)}(?:\s+این\s+(?:محصول|دستگاه|گوشی|تبلت|لپ تاپ|کالا))?\s+(.+?)\s+(?:است|می باشد)",
                    normalized,
                ) or re.fullmatch(
                    rf"(?:the\s+)?{re.escape(label)}(?:\s+of this (?:product|device|item))?\s+(?:is|equals)\s+(.+)",
                    normalized,
                )
                if matched:
                    observed.extend(
                        property_claims(
                            [{"label": label, "value": matched[1]}], source, category=category
                        )
                    )
                    break
        if _PRODUCT_REFERENCE.search(normalized):
            observed.extend(digital_text_claims(category, quote, source))
        for claim in observed:
            claims.append(
                {
                    "field": claim["field"],
                    "value": claim.get("value", claim.get("raw")),
                    "raw": quote,
                    "source": source,
                }
            )
    return claims


def materialize_selected_claims(category, item, source_config):
    """Augment one selected item, never a parent product or sibling option."""
    selected = item.get("_selected_entity")
    if isinstance(selected, dict) and selected.get("unresolved_options"):
        return
    rows = item.get("_selected_properties")
    rows = rows if isinstance(rows, list) and len(rows) <= 160 else []
    rows = [
        row
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("label"), str)
        and 0 < len(row["label"]) <= 160
        and isinstance(row.get("source"), str)
        and 0 < len(row["source"]) <= 300
        and len(json.dumps(row.get("value"), ensure_ascii=False)) <= 1000
    ]
    blocks = item.get("_selected_text")
    blocks = blocks if isinstance(blocks, list) and len(blocks) <= 8 else []
    blocks = [
        block
        for block in blocks
        if isinstance(block, dict)
        and isinstance(block.get("text"), str)
        and isinstance(block.get("source"), str)
        and 0 < len(block["source"]) <= 300
    ]
    if (
        sum(len(block.get("text", "")) for block in blocks if isinstance(block.get("text"), str))
        > 12000
    ):
        blocks = []
    parsed = property_claims(rows, "selected.properties", category=category)
    labelled = []
    for block in blocks:
        parsed.extend(_text_claims(category, block))
        labelled.extend(labelled_text_rows(block.get("text"), block.get("source")))
    parsed.extend(
        approved_identity_claims(category, rows + labelled, source_config, "selected.deterministic")
    )
    existing = item.get("_selected_identity") or []
    if not isinstance(existing, list):
        return
    item["_deterministic_fact_policy"] = "selected-facts-v1"
    keys = {json.dumps(claim, ensure_ascii=False, sort_keys=True) for claim in existing}
    added = []
    for claim in parsed:
        field = claim.get("field")
        if field not in EXACT_FIELDS[category]:
            continue
        try:
            value = normalize_attributes(
                category,
                {
                    field: claim.get("value", claim.get("raw")),
                    "identity_contract": EXACT_CONTRACT,
                },
            ).get(field)
        except (TypeError, ValueError):
            continue
        if value is None or field == "package_signature" and not normalize_package_signature(value):
            continue
        key = json.dumps(claim, ensure_ascii=False, sort_keys=True)
        if key not in keys:
            keys.add(key)
            added.append(claim)
    if added:
        item["_selected_identity"] = [*existing, *added]
