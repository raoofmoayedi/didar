"""A certified marketplace SKU is local to its page, never a global identity."""

import hashlib
import json

from catalog.colors import normalize_color
from catalog.condition import public_condition
from catalog.profiles import (
    EXACT_CONTRACT,
    EXACT_FIELDS,
    normalize_attributes,
    normalize_brand,
    normalize_text,
)

SOURCE_SCOPE = "source_scope"
SOURCE_SCOPE_VERSION = "source-option-v1"


def source_bundle_fingerprint(title, model):
    return hashlib.sha256(
        (normalize_text(title) + "\0" + normalize_text(model)).encode()
    ).hexdigest()


def source_scope_key(category, brand, model, attributes, scope):
    attrs = normalize_attributes(category, {**attributes, "identity_contract": EXACT_CONTRACT})
    known = {field: attrs[field] for field in EXACT_FIELDS[category] if field in attrs}
    if attrs.get("identity_conflicts") or attrs.get("authenticity") == "replica":
        return None
    return hashlib.sha256(
        json.dumps(
            [
                SOURCE_SCOPE_VERSION,
                category,
                normalize_brand(brand),
                normalize_text(model),
                known,
                {key: value for key, value in scope.items() if key != "key"},
            ],
            ensure_ascii=False,
            sort_keys=True,
        ).encode()
    ).hexdigest()


def is_source_scoped(product):
    return isinstance(product.attributes, dict) and SOURCE_SCOPE in product.attributes


def compatible_source_member(product, variant):
    scope = product.attributes.get(SOURCE_SCOPE)
    if (
        not isinstance(scope, dict)
        or scope.get("version") != SOURCE_SCOPE_VERSION
        or scope.get("key") != product.identity_key
        or variant.attributes.get(SOURCE_SCOPE) != scope
        or variant.page_id != scope.get("page_id")
        or variant.category_id != product.category_id
    ):
        return False
    try:
        bundle = scope.get("bundle_fingerprint")
        if bundle and any(
            source_bundle_fingerprint(entity.title, entity.model) != bundle
            for entity in (variant, product)
        ):
            return False
        return all(
            source_scope_key(
                entity.category.slug, entity.brand, entity.model, entity.attributes, scope
            )
            == product.identity_key
            for entity in (variant, product)
        )
    except (KeyError, TypeError, ValueError):
        return False


def source_scope_offer_matches(product, offer):
    if not is_source_scoped(product):
        return True
    scope = product.attributes.get(SOURCE_SCOPE)
    return bool(
        isinstance(scope, dict)
        and normalize_color(offer.color) == scope.get("color")
        and public_condition(offer.condition) == scope.get("condition")
        and (not scope.get("registration") or offer.registration == scope["registration"])
    )
