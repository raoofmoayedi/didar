"""Evidence-based comparison keys, distinct from immutable source-revision keys.

The exact-v2 source hash is deliberately unchanged.  A new canonical product
uses a separate, versioned projection of declared identity discriminators.
Additional known observations still participate in contradiction checks.
"""

import hashlib
import json
import re
from dataclasses import dataclass

from .exact_identity import StrictIdentity, strict_identity
from .macbook import apple_retail_part, apple_silicon_chip, macbook_finishes
from .profiles import (
    ALIASES,
    EXACT_FIELDS,
    UNKNOWN,
    identity_conflicts,
    normalize_attributes,
    normalize_brand,
    normalize_gtin,
    normalize_text,
)

LEGACY_COMPARISON_CONTRACT = "exact-v3"
PACKAGE_REQUIRED_COMPARISON_CONTRACT = "exact-v4"
COMPARISON_CONTRACT = "exact-v5"
NON_IPHONE_PHONE_COMPARISON_CONTRACT = "exact-v6"
ORDINARY_PACKAGE_CONTRACTS = (COMPARISON_CONTRACT, NON_IPHONE_PHONE_COMPARISON_CONTRACT)
COMPARISON_CONTRACTS = (
    LEGACY_COMPARISON_CONTRACT,
    PACKAGE_REQUIRED_COMPARISON_CONTRACT,
    COMPARISON_CONTRACT,
    NON_IPHONE_PHONE_COMPARISON_CONTRACT,
)

# A selected retail-unit identifier can establish facts fixed by that version.
# Commercial terms, capacity, and configurations a retailer can change still
# require their own observations. Known differences are checked separately.
_RETAIL_UNIT_FIELDS = {
    "phone": {"ram_gb", "network"},
    "tablet": {"screen_inches"},
    "laptop": {"screen_inches", "resolution", "panel"},
    "television": {"panel", "resolution", "refresh_hz"},
    "monitor": {"panel", "resolution", "refresh_hz"},
    "audio": {"anc"},
}
_FIXED_HARDWARE_CATEGORIES = {"television", "monitor", "audio", "tablet"}
_PART_NUMBER = re.compile(r"(?=.*[a-z])(?=.*[0-9])[a-z0-9][a-z0-9./_-]{2,63}")
_INTEGRATED_GRAPHICS = re.compile(
    r"(?:intel )?(?:uhd(?: graphics)?(?: [0-9]+)?|hd graphics(?: [0-9]+)?|"
    r"iris xe(?: graphics)?|integrated graphics)"
)

# These are supplemental only when the required, exact category configuration
# is established. An observed contradiction is still a review blocker.
_SUPPLEMENTARY = {
    "clothing": {"material", "fit", "gender", "style", "pattern", "age_group", "age_range"},
}
_FREE_SIZES = {
    "free",
    "free size",
    "free-size",
    "free_size",
    "one size",
    "onesize",
    "one size fits all",
    "فری سایز",
    "تک سایز",
}
_PACKAGE_UNKNOWN = UNKNOWN | {
    "-",
    "—",
    "–",
    "*",
    "any",
    "متغیر",
    "تصادفی",
    "مشخص نشده",
    "طبق تصویر",
    "مطابق تصویر",
    "not specified",
    "standard",
    "standard package",
    "standard retail package",
    "full set",
    "complete set",
    "bundle",
    "kit",
    "استاندارد",
    "بسته استاندارد",
    "بسته بندی استاندارد",
    "محتویات استاندارد",
    "کامل",
    "پک کامل",
    "تمام اقلام",
    "تمام محتویات جعبه",
}
_PACKAGE_CONDITIONAL = re.compile(
    r"(?<!\w)(?:یا|بسته به|در صورت|در صورتی|ممکن است|قابل انتخاب|"
    r"بنا به موجودی|اختیاری|(?:طبق|مطابق) (?:عکس|تصویر|توضیحات)|"
    r"or|optional|depending on|may|choose|varies|as shown|see (?:photo|image|description))(?!\w)"
)
_PACKAGE_TYPES = {
    "standard",
    "body",
    "bundle",
    "kit",
    "full set",
}
_PACKAGE_ALIASES = {
    "استاندارد": "standard",
    "بسته استاندارد": "standard",
    "بسته بندی استاندارد": "standard",
    "standard package": "standard",
    "standard retail package": "standard",
    "فقط بدنه": "body",
    "body only": "body",
    "باندل": "bundle",
    "پک": "bundle",
    "ست": "bundle",
    "کیت": "kit",
}
_OFFER_AND_PROVENANCE = {
    "source_scope",
    "source_identity",
    "unverified_identity_attributes",
    "identity_conflicts",
    "color",
    "warranty",
    "condition",
    "shipping",
    "shipping_toman",
    "price",
    "price_toman",
    "price_kind",
    "availability",
    "merchant_name",
    "comparison_contract",
    "replayed_from_variant",
}


@dataclass(frozen=True)
class ComparisonIdentity(StrictIdentity):
    discriminators: dict
    supplementary: dict
    package_basis: str
    contract: str
    profile_identifier: str = ""


def normalize_package_signature(value):
    """Canonicalize a declared list, without assuming any missing accessory.

    Only reorder explicitly separated top-level items. Keep quantities,
    model suffixes, repetitions, and punctuation inside parentheses intact.
    A slash within a part number is not treated as an item separator.
    """
    if not isinstance(value, str):
        return ""
    value = normalize_text(value)
    if value in _PACKAGE_UNKNOWN or len(value) > 2000 or _PACKAGE_CONDITIONAL.search(value):
        return ""
    if not value:
        return ""
    items, stack, start = [], [], 0
    pairs = {"(": ")", "[": "]", "{": "}"}
    for index, char in enumerate(value):
        if char in pairs:
            stack.append(pairs[char])
        elif char in pairs.values():
            if not stack or stack.pop() != char:
                return ""
        elif not stack and (
            (
                char in ",،;؛|"
                and not (
                    char in ",،"
                    and 0 < index < len(value) - 1
                    and value[index - 1].isdigit()
                    and value[index + 1].isdigit()
                )
            )
            or char == "/"
            and (
                (index > 0 and value[index - 1].isspace())
                or (index + 1 < len(value) and value[index + 1].isspace())
            )
        ):
            item = value[start:index].strip()
            if not item or item in _PACKAGE_UNKNOWN:
                return ""
            items.append(item)
            start = index + 1
    last = value[start:].strip()
    if stack or not last or last in _PACKAGE_UNKNOWN:
        return ""
    items.append(last)
    return " | ".join(sorted(items))


def normalize_package_type(value):
    if not isinstance(value, str):
        return ""
    text = normalize_text(value)
    text = _PACKAGE_ALIASES.get(text, text)
    return text if text in _PACKAGE_TYPES or re.fullmatch(r"mesh [1-9]\d{0,2}", text) else ""


def supplementary_fields(category, attrs):
    """Offer-specific options and uncertain variants are never display-only."""
    fields = set(_SUPPLEMENTARY.get(category, ()))
    if category in {"phone", "tablet"} and attrs.get("sim_configuration") in {
        "single_sim",
        "dual_sim",
        "single_physical",
        "dual_physical",
        "physical_esim",
        "dual_esim",
    }:
        # The exact configuration already determines the independently checked
        # count. eSIM-only does not specify the number of enabled profiles.
        fields.add("sim_count")
    if category == "clothing" and attrs.get("size") not in _FREE_SIZES:
        # Measurements are essential when an orderable size is a range or
        # free-size. Fixed, explicitly qualified sizes can carry extra charts.
        fields.update(("measurements", "size_range"))
    if category == "laptop":
        if attrs.get("disk_type") == "ssd":
            fields.add("ssd_gb")  # Total capacity and disk type already identify it.
        elif attrs.get("disk_type") == "hdd":
            fields.add("hdd_gb")
    return fields


def _version_fixed_fields(category, attrs):
    fields = _RETAIL_UNIT_FIELDS.get(category)
    if not fields:
        return set(), ""
    if normalize_gtin(attrs.get("gtin")):
        return fields, "gtin"
    if category in _FIXED_HARDWARE_CATEGORIES and _PART_NUMBER.fullmatch(
        str(attrs.get("part_number", ""))
    ):
        return fields, "part_number"
    return set(), ""


def _macbook_retail_unit(category, identity, attrs):
    part = apple_retail_part(attrs.get("part_number"))
    return (
        category == "laptop"
        and identity.brand == "apple"
        and attrs.get("macbook_retail_unit") is True
        and part
        and identity.model == part
        and apple_silicon_chip(attrs.get("cpu"))
        and attrs.get("package") in {None, "standard"}
        and not attrs.get("package_signature")
        and attrs.get("pack_count") in {None, 1}
        and attrs.get("disk_type") in {None, "ssd"}
        and attrs.get("gpu_memory_type") in {None, "shared"}
        and not attrs.get("hdd_gb")
        and not attrs.get("vram_gb")
    )


def is_non_iphone_phone(category, brand, model):
    return category == "phone" and not (
        normalize_brand(brand) == "apple"
        or re.search(r"(?<!\w)(?:iphone|آیفون|ایفون)(?!\w)", normalize_text(model))
    )


def comparison_identity(category, brand, model, attributes, *, contract=None, title=""):
    """Project a complete, orderable identity without inventing a default package."""
    non_iphone = is_non_iphone_phone(category, brand, model)
    if contract is None:
        contract = (
            LEGACY_COMPARISON_CONTRACT
            if category == "clothing"
            else NON_IPHONE_PHONE_COMPARISON_CONTRACT
            if non_iphone
            else COMPARISON_CONTRACT
        )
    if contract not in COMPARISON_CONTRACTS:
        raise ValueError(f"Unknown comparison contract: {contract}")
    optional_registration = non_iphone and contract == NON_IPHONE_PHONE_COMPARISON_CONTRACT
    if optional_registration and isinstance(attributes, dict):
        attributes = {
            key: value
            for key, value in attributes.items()
            if ALIASES.get(normalize_text(key), normalize_text(key)) != "registration"
        }
        if isinstance(attributes.get("identity_conflicts"), list):
            attributes["identity_conflicts"] = [
                field for field in attributes["identity_conflicts"] if field != "registration"
            ]
            if not attributes["identity_conflicts"]:
                attributes.pop("identity_conflicts")
    baseline = strict_identity(category, brand, model, attributes)
    attrs = dict(baseline.attributes)
    attrs.pop("comparison_contract", None)
    missing, errors = list(baseline.missing), list(baseline.errors)
    if optional_registration:
        missing = [field for field in missing if field != "registration"]
    if category not in EXACT_FIELDS:
        return ComparisonIdentity(
            category,
            baseline.brand,
            baseline.model,
            attrs,
            baseline.missing,
            baseline.errors,
            None,
            {},
            {},
            "",
            contract,
        )
    signature = normalize_package_signature(attrs.get("package_signature"))
    if "package_signature" in attrs:
        if signature:
            attrs["package_signature"] = signature
        else:
            errors.append("invalid_package_signature")
    package = attrs.get("package")
    basis = ""
    # A standard retail box is not a different hardware configuration. Keep
    # explicit contents, bundle types and quantities, and retain older keys.
    ordinary_packaging = contract in ORDINARY_PACKAGE_CONTRACTS and category != "clothing"
    if ordinary_packaging and normalize_package_type(package) == "standard":
        attrs.pop("package", None)
        package = None
    if package:
        declared = normalize_package_type(package)
        if not declared:
            errors.append("ambiguous_package")
        else:
            basis = "declared"
            attrs["package"] = declared
            if (
                declared in {"bundle", "kit", "full set"}
                and not signature
                and not (category == "camera" and declared == "kit" and attrs.get("lens"))
            ):
                missing.append("package_signature")
            if declared == "kit" and category == "camera" and not attrs.get("lens"):
                missing.append("lens")
            if declared.startswith("mesh ") and attrs.get("pack_count") != int(declared.split()[1]):
                errors.append("conflicting_package_quantity")
    elif signature and (
        category != "camera" or attrs.get("lens") or not normalize_gtin(attrs.get("gtin"))
    ):
        # Explicit declared contents can distinguish commercial packages even
        # when the merchant never calls one a "standard" box.
        basis = "contents"
        if category == "camera" and not attrs.get("lens"):
            # A generic list containing a body or lens is not an exact optical
            # configuration. Body-only declarations or selected retail-unit
            # GTINs can establish this separately.
            missing.append("lens")
    elif normalize_gtin(attrs.get("gtin")):
        # A selected, valid retail-unit identifier is an alternative, not a
        # claim that the unit is standard or includes an unspecified accessory.
        basis = "gtin"
    elif (
        category == "clothing"
        and attrs.get("pack_count") == 1
        and any(attrs.get(field) for field in ("article_number", "style_code", "part_number"))
    ):
        basis = "single_article"
    elif ordinary_packaging:
        # The optical configuration of a camera still needs an actual lens,
        # selected retail identifier, or explicit body/kit declaration.
        if category == "camera" and not attrs.get("lens"):
            missing.append("lens")
        else:
            basis = "ordinary"
        missing = [field for field in missing if field != "package"]
    if basis:
        missing = [field for field in missing if field != "package"]

    extra = supplementary_fields(category, attrs)
    identifier = ""
    if contract != LEGACY_COMPARISON_CONTRACT and category != "clothing":
        fixed_fields, identifier = _version_fixed_fields(category, attrs)
        if _macbook_retail_unit(category, baseline, attrs):
            # The selected Apple retail part fixes graphics and panel details.
            # RAM and storage must still be observed for the offered unit.
            basis, identifier = "apple_retail_part", "part_number"
            finishes = macbook_finishes(title, attrs.get("macbook_finish"))
            if len(finishes) > 1 or attrs.get("macbook_finish_conflict"):
                errors.append("macbook_finish_conflict")
            elif finishes:
                attrs["macbook_finish"] = finishes.pop()
            fixed_fields |= {
                "package",
                "pack_count",
                "gpu",
                "gpu_memory_type",
                "vram_gb",
                "disk_type",
                "ssd_gb",
                "screen_inches",
                "resolution",
                "panel",
            }
        extra.update(fixed_fields)
        missing = [field for field in missing if field not in fixed_fields]
        if attrs.get("sim_configuration") == "esim_only" and "sim_count" not in attrs:
            missing.append("sim_count")
        if category == "laptop" and (
            attrs.get("gpu_memory_type") == "shared"
            or attrs.get("gpu_memory_type") is None
            and _INTEGRATED_GRAPHICS.fullmatch(str(attrs.get("gpu", "")))
        ):
            extra.add("vram_gb")
            missing = [field for field in missing if field != "vram_gb"]
    discriminators = {
        field: attrs[field]
        for field in EXACT_FIELDS[category]
        if field in attrs and field not in extra
    }
    supplementary = {
        field: value
        for field, value in attrs.items()
        if field not in discriminators
        and field not in _OFFER_AND_PROVENANCE | {"identity_contract"}
    }
    missing, errors = tuple(dict.fromkeys(missing)), tuple(dict.fromkeys(errors))
    key = None
    if not missing and not errors and basis:
        key = hashlib.sha256(
            json.dumps(
                [
                    contract,
                    category,
                    baseline.brand,
                    baseline.model,
                    basis,
                    discriminators,
                ],
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
    return ComparisonIdentity(
        category,
        baseline.brand,
        baseline.model,
        attrs,
        missing,
        errors,
        key,
        discriminators,
        supplementary,
        basis,
        contract,
        identifier,
    )


def comparison_conflicts(category, left, right):
    """Known differences, including known descriptive differences, are not ignored."""
    sides = [normalize_attributes(category, attrs) for attrs in (left, right)]
    for attrs in sides:
        if signature := normalize_package_signature(attrs.get("package_signature")):
            attrs["package_signature"] = signature
        if package := normalize_package_type(attrs.get("package")):
            attrs["package"] = package
    conflicts = identity_conflicts(category, *sides)
    left_finish, right_finish = (attrs.get("macbook_finish") for attrs in sides)
    if category == "laptop" and left_finish and right_finish and left_finish != right_finish:
        conflicts.append("macbook_finish")
    return conflicts


def is_comparison_catalog(product):
    return (
        isinstance(product.attributes, dict)
        and product.attributes.get("comparison_contract") in COMPARISON_CONTRACTS
    )


def catalog_identity(product, entity=None):
    """Evaluate a candidate using the canonical product's original policy."""
    entity = entity if entity is not None else product
    values = (entity.category.slug, entity.brand, entity.model, entity.attributes)
    if is_comparison_catalog(product):
        return comparison_identity(
            *values, contract=product.attributes["comparison_contract"], title=entity.title
        )
    return strict_identity(*values)


def _compatible_member_identity(product, variant, canonical=None):
    if product.category_id != variant.category_id:
        return None
    canonical = canonical or catalog_identity(product)
    candidate = catalog_identity(product, variant)
    if (
        not canonical.eligible
        or candidate.key != product.identity_key
        or canonical.key != candidate.key
    ):
        return None
    if is_comparison_catalog(product) and comparison_conflicts(
        canonical.category, canonical.attributes, candidate.attributes
    ):
        return None
    return candidate


def compatible_catalog_member(product, variant, *, canonical=None):
    """Price/display membership guard for old exact-v2 and new comparison catalogs."""
    from catalog.source_scope import compatible_source_member, is_source_scoped

    if is_source_scoped(product):
        return compatible_source_member(product, variant)
    return _compatible_member_identity(product, variant, canonical) is not None


def compatible_member_ids(product, variants):
    from catalog.source_scope import compatible_source_member, is_source_scoped

    if is_source_scoped(product):
        return [variant.pk for variant in variants if compatible_source_member(product, variant)]
    canonical = catalog_identity(product)
    accepted = []
    aggregate = dict(canonical.attributes)
    for variant in variants:
        current = _compatible_member_identity(product, variant, canonical)
        if current is None:
            continue
        if is_comparison_catalog(product):
            if comparison_conflicts(canonical.category, aggregate, current.attributes):
                # A damaged membership must not publish an ambiguous comparison
                # merely because the canonical did not record the disputed field.
                return []
            aggregate.update(current.attributes)
        accepted.append(variant.pk)
    return accepted


def canonical_attributes(identity, peers=()):
    """Keep verified display specifications separately from the comparison key."""
    attrs = {
        **identity.discriminators,
        "identity_contract": identity.attributes["identity_contract"],
    }
    values = {}
    for peer in (identity, *peers):
        for field, value in peer.supplementary.items():
            values.setdefault(field, []).append(value)
    for field, observations in values.items():
        if all(value == observations[0] for value in observations):
            attrs[field] = observations[0]
    attrs["comparison_contract"] = identity.contract
    return attrs
