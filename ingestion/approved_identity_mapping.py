"""Apply explicitly approved merchant label mappings to selected raw evidence."""

import re

from catalog.colors import normalize_color
from catalog.exact_identity import strict_identity
from catalog.profiles import (
    EXACT_CONTRACT,
    EXACT_FIELDS,
    NUMERIC,
    UNKNOWN,
    normalize_attributes,
    normalize_text,
)
from ingestion.digital_evidence import (
    _LABELS,
    _number_words,
    digital_property_claims,
    digital_typed_fields,
)
from ingestion.identity_evidence import _PACKAGE_ALIASES, _property_field

_UNIT_LABEL = re.compile(r"(.+?)\s*[\[(]([^()[\]]+)[\])]$")
_NUMBER = r"(?:\d{1,3}(?:[,\s]\d{3})+|\d+)(?:\.\d+)?"
_ALTERNATIVES = re.compile(r"(?<!\w)(?:or|یا|any|all|انتخاب کنید|متغیر|تصادفی)(?!\w)")
_UNKNOWN_VALUES = UNKNOWN | {"-", "—", "–", "*", "متنوع"}
_BOOLEAN_WORDS = {"true", "false", "yes", "no", "بله", "خیر", "دارد", "ندارد"}
_ENTITY_LABELS = {
    "brand",
    "model",
    "model number",
    "برند",
    "نام برند",
    "مدل",
    "مدل محصول",
    "شماره مدل",
}


def normalize_source_label(label):
    """Use one bounded normalized spelling for configuration and source evidence."""
    if not isinstance(label, str) or len(label) > 160:
        return ""
    return normalize_text(label).rstrip(":：").strip()


def approved_mapping_field(config, category, label):
    if (
        not isinstance(config, dict)
        or not isinstance(category, str)
        or category not in EXACT_FIELDS
    ):
        return None
    mappings = config.get("identity_label_map")
    category_map = mappings.get(category) if isinstance(mappings, dict) else None
    approved = (
        category_map.get(normalize_source_label(label)) if isinstance(category_map, dict) else None
    )
    field = approved.get("field") if isinstance(approved, dict) else None
    return field if isinstance(field, str) and field in EXACT_FIELDS[category] else None


def recognized_identity_label(category, label):
    """Avoid suggesting or applying mappings for already understood labels."""
    normalized = normalize_source_label(label)
    if not normalized or not isinstance(category, str) or category not in EXACT_FIELDS:
        return False
    unit = _UNIT_LABEL.fullmatch(normalized)
    candidates = {normalized, unit[1]} if unit else {normalized}
    if candidates & _ENTITY_LABELS or any(_property_field(value, category) for value in candidates):
        return True
    for field in digital_typed_fields(category):
        if candidates & {
            normalize_source_label(value) for value in (field, *_LABELS.get(field, ()))
        }:
            return True
    if category == "watch" and candidates & set(_LABELS["network"]):
        return True
    # Retailer and WooCommerce adapters also recognize specialized labels. Lazy
    # imports avoid cycles while their crawlers use this shared helper.
    from ingestion.retailers import ATTRIBUTE_LABELS

    if any(
        candidates & {normalize_source_label(value) for value in (field, *aliases)}
        for field, aliases in ATTRIBUTE_LABELS.items()
        if field in EXACT_FIELDS[category]
    ):
        return True
    if category == "clothing":
        from ingestion.clothing_crawler import _property_field as clothing_property_field

        return any(clothing_property_field(value) for value in candidates)
    return False


def _numeric_value(category, field, label, raw):
    if isinstance(raw, bool):
        return None
    text = _number_words(normalize_text(raw)).replace("٫", ".").replace("٬", ",")
    unit_label = _UNIT_LABEL.fullmatch(label)
    units = unit_label[2] if unit_label else ""
    if re.fullmatch(_NUMBER, text):
        if label == field:
            return text
        return f"{text} {units}" if units else None
    # A value whose own explicit unit contradicts the property label is
    # disputed, even when both units belong to the same dimension.
    match = re.fullmatch(rf"({_NUMBER})\s*([^\d]+)", text)
    if units and match:
        try:
            by_label = normalize_attributes(
                category, {field: f"1 {units}", "identity_contract": EXACT_CONTRACT}
            )[field]
            by_value = normalize_attributes(
                category, {field: f"1 {match[2]}", "identity_contract": EXACT_CONTRACT}
            )[field]
        except (KeyError, ValueError, TypeError):
            return None
        if by_label != by_value:
            return None
    return text


def normalized_mapped_claim(category, raw_label, raw_value, field, source):
    """Interpret only the requested allowed field using its existing value contract."""
    label = normalize_source_label(raw_label)
    if (
        not label
        or not isinstance(category, str)
        or not isinstance(field, str)
        or field not in EXACT_FIELDS.get(category, ())
    ):
        return None
    if not isinstance(source, str) or not source.strip() or len(source) > 1000:
        return None
    if not isinstance(raw_value, (str, int, float, bool)):
        if field != "measurements" or not isinstance(raw_value, dict):
            return None
    if isinstance(raw_value, str) and len(raw_value) > 1000:
        return None
    text = normalize_text(raw_value)
    if text in _UNKNOWN_VALUES or (
        isinstance(raw_value, bool) and field not in {"anc", "copy_playable"}
    ):
        return None
    if field not in {"anc", "copy_playable"} and text in _BOOLEAN_WORDS:
        return None
    if field in NUMERIC:
        candidate = _numeric_value(category, field, label, raw_value)
        if candidate is None:
            return None
    else:
        candidate = raw_value
    if field in digital_typed_fields(category):
        # Digital values such as registry, active noise cancellation, SIM type
        # and connection are enumerated by the same parser as built-in labels.
        claims = digital_property_claims(
            category, [{"label": field, "value": candidate, "source": source}], source
        )
        distinct = {claim["value"] for claim in claims if claim["field"] == field}
        if len(distinct) != 1:
            return None
        candidate = next(iter(distinct))
    elif field == "package":
        candidate = _PACKAGE_ALIASES.get(text, text)
        if candidate not in {"standard", "body", "kit", "bundle"}:
            return None
    elif field == "authenticity":
        if text in {"original", "genuine", "اصل", "اصلی"}:
            candidate = "original"
        elif text in {"replica", "fake", "copy", "غیر اصل", "تقلبی", "کپی", "فیک"}:
            candidate = "replica"
        else:
            return None
    elif field == "colorway":
        candidate = normalize_color(raw_value)
        if not candidate or re.search(r"[,،;/|]", candidate):
            return None
    if (
        isinstance(candidate, str)
        and field not in {"material", "measurements", "package_signature"}
        and _ALTERNATIVES.search(normalize_text(candidate))
    ):
        return None
    identity = strict_identity(category, "mapped", "mapped", {field: candidate})
    if identity.errors or field not in identity.attributes:
        return None
    normalized = identity.attributes[field]
    if field in {"anc", "copy_playable"} and type(normalized) is not bool:
        return None
    return {
        "field": field,
        "raw": raw_value,
        "value": normalized,
        "source": source,
        "raw_label": raw_label,
    }


def approved_identity_claims(category, rows, config, source):
    """Inspect only the selected rows supplied by the crawler's scope checks."""
    if isinstance(rows, dict):
        rows = [{"label": label, "value": value} for label, value in rows.items()]
    claims = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        raw_label = row.get("raw_label", row.get("label"))
        field = approved_mapping_field(config, category, raw_label)
        if not field:
            continue
        if recognized_identity_label(category, raw_label) or recognized_identity_label(
            category, row.get("label")
        ):
            continue
        path = row.get("source") or f"{source}.{normalize_source_label(raw_label)}"
        claim = normalized_mapped_claim(category, raw_label, row.get("value"), field, path)
        if claim:
            claim["approved_mapping"] = {
                "category": category,
                "label": normalize_source_label(raw_label),
                "field": field,
            }
            claims.append(claim)
    return claims
