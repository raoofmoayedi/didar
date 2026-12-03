"""Certify seller rows of one selected marketplace option from stored evidence."""

import re
from urllib.parse import urlsplit

from catalog.colors import normalize_color
from catalog.condition import public_condition
from catalog.profiles import UNKNOWN, normalize_brand, normalize_text
from catalog.source_scope import SOURCE_SCOPE_VERSION, source_bundle_fingerprint, source_scope_key
from ingestion.identity_evidence import PUBLIC_IDENTITY_SCOPE
from ingestion.retailer_claims import explicit_package


def _color_option(item):
    proof = item.get("_color_evidence") or {}
    if not isinstance(proof, dict) or proof.get("status") != "observed":
        return None
    color = normalize_color(item.get("color"))
    code = str(proof.get("code") or "").strip()
    if not color or not code or normalize_color(proof.get("value")) != color:
        return None
    if not any(
        isinstance(row, dict)
        and row.get("source") == "seller_items_component.color"
        and not row.get("ambiguous")
        and normalize_color(row.get("normalized")) == color
        and str(row.get("code") or "").strip() == code
        for row in proof.get("observations", [])
    ):
        return None
    return color, code


def source_scope_for_record(page, variant, offer, record, item):
    """No cross-page inference; even incomplete identities need an exact option.

    Technolife records carry seller-only color groups. The older parser did not
    persist the shared-color flag; recover only a complete, single-color seller
    cohort with explicit option evidence and no variant-specific identities.
    """
    if page.source.adapter != "technolife" or not isinstance(item, dict):
        return None
    if (
        record.get("_identity_source_scope") != PUBLIC_IDENTITY_SCOPE
        or record.get("_variants_complete") is not True
    ):
        return None
    category = variant["category"].slug
    if category == "clothing" or record.get("category") != category:
        return None
    external_id = str(record.get("external_id", ""))
    code = external_id.removeprefix("TLP-")
    if (
        external_id != page.external_id
        or not re.fullmatch(r"\d+", code)
        or not re.match(rf"^/product-{code}(?:/|$)", urlsplit(page.url).path)
    ):
        return None
    brand, model = normalize_brand(variant["brand"]), normalize_text(variant["model"])
    if (
        brand in UNKNOWN
        or model in UNKNOWN
        or normalize_brand(record.get("brand")) != brand
        or normalize_text(record.get("model")) != model
        or normalize_text(item.get("title", record.get("title")))
        != normalize_text(variant["title"])
    ):
        return None
    retailer = record.get("_retailer_evidence") or {}
    if not isinstance(retailer, dict):
        return None
    field_evidence = retailer.get("field_evidence") or {}
    if not isinstance(field_evidence, dict):
        return None
    model_proof = field_evidence.get("model") or {}
    if not isinstance(model_proof, dict):
        return None
    if (
        model_proof.get("status") != "observed"
        or normalize_text(model_proof.get("value")) != model
        or not any(
            isinstance(row, dict) and row.get("source") and row.get("raw")
            for row in model_proof.get("observations", [])
        )
    ):
        return None
    option = _color_option(item)
    if option is None or normalize_color(offer.get("color")) != option[0]:
        return None
    merchant = normalize_text(item.get("marketplace_seller"))
    if not merchant or merchant != normalize_text(offer.get("merchant_name")):
        return None
    entity = item.get("_selected_entity") or {}
    if not isinstance(entity, dict):
        return None
    items = record.get("variants")
    if (
        not isinstance(items, list)
        or len(items) < 2
        or any(not isinstance(row, dict) for row in items)
    ):
        return None
    if retailer.get("shared_color_entity") is True:
        if (
            entity.get("scope") != "product_color_options"
            or not entity.get("source")
            or entity.get("unresolved_options")
            or normalize_brand(entity.get("brand")) != brand
            or normalize_text(entity.get("model")) != model
        ):
            return None
    elif retailer.get("shared_color_entity") is False or entity:
        return None
    else:
        # Legacy retailer snapshots: evidence must describe nothing other than
        # seller choices for the same single observed color option.
        if "regular seller_items only" not in str(retailer.get("payment_source", "")):
            return None
        for row in items:
            if (
                _color_option(row) != option
                or not normalize_text(row.get("marketplace_seller"))
                or row.get("attributes")
                or row.get("_selected_identity")
                or row.get("_selected_entity")
                or normalize_brand(row.get("brand", record.get("brand"))) != brand
                or normalize_text(row.get("model", record.get("model"))) != model
                or normalize_text(row.get("title", record.get("title")))
                != normalize_text(variant["title"])
            ):
                return None
    _, package = explicit_package({}, variant["title"], model)
    bundle_fingerprint = ""
    if package.get("status") == "conflict":
        return None
    if package.get("status") == "ambiguous":
        # The package composition is not sufficient for a global identity.
        # However, a fixed console bundle on one marketplace product page
        # can be compared across its explicitly selected seller-only options.
        # Keep the literal bundle title in the local identity fingerprint:
        # changing accessories or the page must produce a different key.
        title = normalize_text(variant["title"])
        if (
            category != "console"
            or len(variant["title"]) > 255
            or retailer.get("shared_color_entity") is not True
            or not package.get("observations")
            or any(row.get("source") != "title/model" for row in package["observations"])
            or re.search(
                r"(?<!\w)(?:یا|اختیاری|بنا به موجودی|بسته به|قابل انتخاب|"
                r"or|optional|depending on|choose|varies)(?!\w)",
                title + " " + model,
            )
            or any(
                not isinstance(row.get("_selected_entity"), dict)
                or row["_selected_entity"].get("scope") != "product_color_options"
                or row["_selected_entity"].get("unresolved_options")
                or normalize_brand(row["_selected_entity"].get("brand")) != brand
                or normalize_text(row["_selected_entity"].get("model")) != model
                or normalize_text(row.get("title", record.get("title"))) != title
                or _color_option(row) != option
                for row in items
            )
        ):
            return None
        bundle_fingerprint = source_bundle_fingerprint(title, model)
    # Registry/activation can be different seller terms on an Apple phone.
    # Never fill those missing distinctions merely because sellers share a page.
    registration = ""
    if category == "phone" and brand == "apple":
        registration = offer.get("registration")
        evidence = item.get("_registration_evidence") or {}
        if (
            registration not in {"registered", "unregistered"}
            or evidence.get("status") != "observed"
            or evidence.get("value") != registration
        ):
            return None
    scope = {
        "version": SOURCE_SCOPE_VERSION,
        "page_id": page.pk,
        "color": option[0],
        "option_code": option[1],
        "condition": public_condition(offer.get("condition")),
        "registration": registration,
    }
    if bundle_fingerprint:
        scope["bundle_fingerprint"] = bundle_fingerprint
    try:
        key = source_scope_key(category, brand, model, variant["attributes"], scope)
    except (TypeError, ValueError):
        return None
    return {**scope, "key": key} if key else None
