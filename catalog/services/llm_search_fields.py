"""Schema and evidence checks for model-extracted shopping attributes."""

import re
from difflib import SequenceMatcher

from catalog.colors import COLOR_ALIASES, normalize_color, query_color
from catalog.profiles import (
    CLOTHING_ATTRIBUTES,
    LABELS,
    PROFILES,
    UNKNOWN,
    normalize_text,
)
from catalog.services.model_search import model_query, query_storage
from catalog.services.numeric_ranges import (
    NUMERIC_FIELDS,
    OPERATORS,
    RANGE_FIELDS,
    explicit_operator,
    trailing_operator,
)
from catalog.services.search_aliases import (
    BRAND_GROUPS,
    CATEGORY_TERMS,
    FAMILY_CATEGORIES,
    normalize_search_brand,
    screen_measurement,
)
from catalog.services.search_preferences import PREFERENCES
from catalog.services.search_registry import (
    BOOLEAN_FIELDS,
    COMMON_FIELDS,
    SPEC_FIELDS,
    allowed_fields,
    search_registry,
)
from catalog.services.spec_matching import normalized_spec

FIELDS = COMMON_FIELDS + SPEC_FIELDS
_LITERAL_FIELDS = ("product_terms", "model_phrase", "visual_description", "purpose")
_RAM = re.compile(r"(?<!\w)(?:ram|رم)(?!\w)")
_NEGATED = re.compile(r"(?<!\w)(?:نه|بدون|غیر از|not|without)\s*$")


def schema_fields(fields=None):
    fields = fields or FIELDS
    return {
        "filters": {
            "type": "array",
            "maxItems": min(20, len(fields)),
            "items": {
                "type": "object",
                "properties": {
                    "field": {"type": "string", "enum": list(fields)},
                    "value": {
                        "anyOf": [
                            {"type": "string"},
                            {"type": "number"},
                            {"type": "boolean"},
                        ]
                    },
                    "phrase": {"type": "string"},
                    "operator": {"type": "string", "enum": ["eq", *OPERATORS]},
                },
                "required": ["field", "value", "phrase", "operator"],
                "additionalProperties": False,
            },
        },
        **{name: {"type": "string"} for name in _LITERAL_FIELDS},
        "preference_ids": {
            "type": "array",
            "items": {"type": "integer"},
            "maxItems": 3,
        },
        "correction": {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "properties": {
                        "original": {"type": "string"},
                        "replacement": {"type": "string"},
                    },
                    "required": ["original", "replacement"],
                    "additionalProperties": False,
                },
            ],
        },
    }


def literal_match(text, phrase):
    if not isinstance(phrase, str) or not phrase.strip() or len(phrase) > 200:
        return None
    match = re.search(r"(?<!\w)" + re.escape(phrase.strip()) + r"(?!\w)", text)
    return match if match and not _NEGATED.search(text[: match.start()]) else None


def _value(field, raw, phrase, category=""):
    if field == "in_stock":
        return (
            True
            if raw is True and re.search(r"(?<!\w)(?:موجود(?:ها|ی)?|stock)(?!\w)", phrase)
            else None
        )
    if field in {"storage_gb", "ram_gb", "screen_inches"}:
        if type(raw) not in (int, float):
            return None
        if field == "screen_inches":
            return raw if screen_measurement(phrase) == raw else None
        if (field == "ram_gb") != bool(_RAM.search(phrase)):
            return None
        maximum = 2048 if field == "ram_gb" else 1_000_000
        amount = query_storage(phrase)
        if amount is None and field == "ram_gb":
            literal = re.fullmatch(r"(?:رم|ram)\s+(\d+)|(\d+)\s+(?:رم|ram)", phrase)
            if literal:
                amount = int(literal.group(1) or literal.group(2))
        if amount is None and explicit_operator(phrase):
            marker = r"(?:رم|ram)" if field == "ram_gb" else r"(?:حافظه|ظرفیت|storage)"
            numbers = re.findall(r"(?<!\w)\d+(?!\w)", phrase)
            if re.search(marker, phrase) and len(numbers) == 1:
                amount = int(numbers[0])
        return int(raw) if 0 < raw <= maximum and amount == raw else None
    if field in NUMERIC_FIELDS:
        if type(raw) not in (int, float) or not 0 < raw < 10_000_000:
            return None
        # The normalized contract supplies the actual unit conversion. Only
        # the amount stated in the literal evidence can support the claim.
        amounts = re.findall(
            r"(?<!\w)\d+(?:[.٫]\d+)?(?:\s*(?:گیگ(?:ابایت)?|ترابایت|ترا|gb|tb|hz|khz|هرتز|"
            r"کیلوهرتز|mm|cm|میلی\s*متر|سانتی\s*متر|mp|مگا\s*پیکسل|mah|میلی\s*آمپر\s*ساعت|عدد))?",
            phrase,
        )
        label = normalize_text(LABELS[field]).split("(", 1)[0]
        hints = set(label.split()) | {field.split("_")[0]}
        hint = any(word in phrase.split() for word in hints if len(word) > 2)
        if not hint and not any(re.search(r"[^\d.٫\s]", amount) for amount in amounts):
            return None
        values = {normalized_spec(category or "phone", field, amount) for amount in amounts} - {
            None
        }
        return raw if values == {raw} and not phrase.strip().isdigit() else None
    if field in BOOLEAN_FIELDS:
        if type(raw) is not bool:
            return None
        negative = bool(re.search(r"(?<!\w)(?:بدون|ندارد|نمی|no|without)(?!\w)", phrase))
        label = normalize_text(LABELS[field])
        return (
            raw
            if raw != negative
            and (label in phrase or field in phrase or field.replace("_", " ") in phrase)
            else None
        )
    if not isinstance(raw, str) or len(raw) > 100 or normalize_text(raw) in UNKNOWN:
        return None
    text = normalize_text(raw)
    if field == "category":
        explicit = {
            slug
            for name, slug in (CATEGORY_TERMS | FAMILY_CATEGORIES).items()
            if re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", phrase)
        }
        return text if text in PROFILES and (not explicit or explicit == {text}) else None
    if field == "brand":
        brand = normalize_search_brand(text)
        observed = normalize_search_brand(phrase)
        # Do not let a generated brand contradict another explicit brand.
        if observed in BRAND_GROUPS and observed != brand:
            return None
        aliases = (brand, *BRAND_GROUPS.get(brand, ()))
        if observed == brand or any(
            SequenceMatcher(None, normalize_text(phrase), normalize_text(alias)).ratio() >= 0.74
            for alias in aliases
        ):
            return brand
        return None
    if field == "color":
        color = normalize_color(text)
        actual, _ = query_color(phrase, "visual")
        if actual:
            return color if actual == color else None
        evidence = normalize_color(phrase.removeprefix("رنگ ").strip())
        if evidence == color:
            return color
        # A model may correct a typo, but not invent an unrelated colour.
        aliases = COLOR_ALIASES.get(color, ())
        return (
            color
            if any(SequenceMatcher(None, evidence, a).ratio() >= 0.75 for a in aliases)
            else None
        )
    category = category or (
        "clothing"
        if field in CLOTHING_ATTRIBUTES
        else "tablet"
        if field == "connectivity"
        else "console"
    )
    try:
        normalized = normalized_spec(category, field, text)
        evidence = normalized_spec(category, field, phrase)
        if normalized and (
            normalized == evidence
            or re.search(r"(?<!\w)" + re.escape(text) + r"(?!\w)", normalize_text(phrase))
        ):
            return normalized
    except ValueError:
        pass
    return None


def validate_fields(query, value, *, category="", registry=None):
    registry = registry if registry is not None else search_registry()
    raw_claims = value.get("filters", []) if isinstance(value.get("filters"), list) else []
    inferred_categories = {
        found
        for claim in raw_claims
        if isinstance(claim, dict)
        and claim.get("field") == "category"
        and literal_match(query, claim.get("phrase"))
        and (found := _value("category", claim.get("value"), claim["phrase"]))
    }
    scope = category or (next(iter(inferred_categories)) if len(inferred_categories) == 1 else "")
    permitted = set(allowed_fields(registry, scope))
    claims, phrases = {}, {}
    seen = set()
    for claim in raw_claims:
        if not isinstance(claim, dict) or set(claim) not in (
            {"field", "value", "phrase"},
            {"field", "value", "phrase", "operator"},
        ):
            continue
        field, phrase = claim["field"], claim["phrase"]
        if not isinstance(field, str):
            continue
        op = claim.get("operator", "eq")
        if not isinstance(op, str) or (
            op != "eq" and (field not in NUMERIC_FIELDS or op not in OPERATORS)
        ):
            continue
        key = field if op == "eq" else f"{field}_{op}"
        match = literal_match(query, phrase)
        if (
            field not in permitted
            or key in seen
            or not match
            or re.search(r"^\s*(?:یا\b|نباش)", query[match.end() :])
            or re.search(r"(?<!\w)یا\s*$", query[: match.start()])
            or (
                field == "ram_gb"
                and re.search(r"(?:رم|ram)$", phrase)
                and re.match(r"\s*\d", query[match.end() :])
            )
        ):
            if key in seen:
                claims.pop(key, None)
                phrases.pop(key, None)
            continue
        seen.add(key)
        if field in NUMERIC_FIELDS:
            # The LLM chooses the operator. A literal comparator must support it.
            actual_op = explicit_operator(phrase)
            if op != "eq" and actual_op != op:
                continue
            if op == "eq" and (actual_op or trailing_operator(query[: match.start()])):
                continue
        normalized = _value(field, claim["value"], phrase, scope)
        if normalized is not None:
            claims[key], phrases[key] = normalized, phrase
    for key in list(claims):
        if key in RANGE_FIELDS:
            field, _ = RANGE_FIELDS[key]
            claims.pop(field, None)
            phrases.pop(field, None)
    output = {"filters": claims, "filter_phrases": phrases}
    for name in _LITERAL_FIELDS:
        phrase = value.get(name, "")
        output[name] = phrase if literal_match(query, phrase) else ""
    # Appearance or use-case extraction must never consume the exact model.
    if output["visual_description"] and (
        model_query(output["visual_description"])
        or output["model_phrase"]
        and output["model_phrase"] in output["visual_description"]
    ):
        output["visual_description"] = ""
    if output["model_phrase"] and output["model_phrase"] in output["purpose"]:
        output["purpose"] = ""
    ids = value.get("preference_ids", [])
    options = PREFERENCES.get(category or claims.get("category"), ())
    output["preference_ids"] = (
        ids
        if output["purpose"]
        and isinstance(ids, list)
        and len(ids) <= 3
        and all(type(i) is int and 1 <= i <= len(options) for i in ids)
        and len(set(ids)) == len(ids)
        else []
    )
    correction = value.get("correction")
    output["correction"] = (
        correction
        if isinstance(correction, dict)
        and set(correction) == {"original", "replacement"}
        and literal_match(query, correction["original"])
        and all(
            isinstance(v, str) and v.isalpha() and 2 <= len(v) <= 24 for v in correction.values()
        )
        else None
    )
    return output
