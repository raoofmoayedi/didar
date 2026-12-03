"""Match merchants of one proven marketplace option without global guesses."""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from catalog.models import CatalogProduct, MatchLabel, RetailerVariant
from catalog.profiles import EXACT_CONTRACT, EXACT_FIELDS, normalize_attributes, normalize_text
from catalog.source_scope import SOURCE_SCOPE, compatible_source_member, is_source_scoped
from ingestion.source_scope import source_scope_for_record
from matching.evidence import evidence_snapshot_for_variant


def source_option_proof(variant):
    source = variant.page.source
    if (
        source.adapter != "technolife"
        or source.store.is_demo
        or not source.enabled
        or not source.store.is_active
        or not variant.is_current
    ):
        return None
    prefetched = getattr(variant, "_repair_offers", None)
    offer = (
        next(
            (
                row
                for row in prefetched
                if row.seller_id == source.store_id and row.price_toman and row.price_toman > 0
            ),
            None,
        )
        if prefetched is not None
        else variant.offers.filter(seller_id=source.store_id, price_toman__gt=0).first()
    )
    if offer is None:
        return None
    linked = evidence_snapshot_for_variant(variant)
    if linked["status"] != "linked":
        return None
    scope = source_scope_for_record(
        variant.page,
        {
            "category": variant.category,
            "brand": variant.brand,
            "model": variant.model,
            "title": variant.title,
            "attributes": variant.attributes,
        },
        {
            "color": offer.color,
            "merchant_name": offer.merchant_name,
            "condition": offer.condition,
            "registration": offer.registration,
        },
        linked["snapshot"].raw_data,
        linked["item"],
    )
    if scope is None:
        return None
    return {
        "scope": scope,
        "merchant": normalize_text(offer.display_seller),
        "snapshot_id": linked["snapshot"].pk,
    }


def match_source_group(variant, expected):
    from matching.exact_catalog import _source_proof, exact_identity_for
    from matching.services import _record, _signature, _validate_pair

    proof = source_option_proof(variant)
    if not proof:
        return None
    scope = proof["scope"]
    key = scope["key"]
    with transaction.atomic():
        rows = list(
            RetailerVariant.objects.select_for_update(of=("self",))
            .filter(
                Q(product__isnull=True) | Q(product__identity_key=key),
                page_id=variant.page_id,
                category_id=variant.category_id,
                is_current=True,
                human_verified=False,
                status__in=("unmatched", "review", "matched"),
            )
            .exclude(reviews__status="deferred")
            .select_related("category", "page__source__store")
            .order_by("pk")
        )
        seed = next((row for row in rows if row.pk == variant.pk), None)
        if seed is None or _signature(seed) != expected:
            raise ValidationError("Marketplace option changed during matching.")
        members = []
        for row in rows:
            identity = exact_identity_for(row)
            if identity.errors:
                continue
            row_proof = source_option_proof(row)
            if not row_proof or row_proof["scope"] != scope:
                continue
            # Prefer the global exact contract whenever that evidence exists.
            if not row.product_id and identity.eligible and _source_proof(row, identity):
                continue
            members.append((row, row_proof))
        if not any(row.pk == seed.pk for row, _ in members):
            return None
        product = (
            CatalogProduct.objects.select_for_update(of=("self",)).filter(identity_key=key).first()
        )
        if product:
            if (
                not product.is_active
                or not is_source_scoped(product)
                or product.attributes.get(SOURCE_SCOPE) != scope
            ):
                return None
            if any(
                not compatible_source_member(product, current)
                for current in product.variants.filter(is_current=True).select_related("category")
            ):
                return None
            rejected = set(
                MatchLabel.objects.filter(
                    product=product, label="different", is_active=True
                ).values_list("variant_id", flat=True)
            )
            members = [(row, evidence) for row, evidence in members if row.pk not in rejected]
        if not any(row.pk == seed.pk for row, _ in members):
            return None
        if not product and len({evidence["merchant"] for _, evidence in members}) < 2:
            return None
        created = False
        if product is None:
            attrs = normalize_attributes(
                seed.category.slug, {**seed.attributes, "identity_contract": EXACT_CONTRACT}
            )
            product, created = CatalogProduct.objects.get_or_create(
                identity_key=key,
                defaults={
                    "category": seed.category,
                    "title": seed.title[:255],
                    "brand": seed.brand,
                    "model": seed.model,
                    "image_url": seed.image_url,
                    "attributes": {
                        **{
                            field: attrs[field]
                            for field in EXACT_FIELDS[seed.category.slug]
                            if field in attrs
                        },
                        "identity_contract": EXACT_CONTRACT,
                        SOURCE_SCOPE: scope,
                    },
                },
            )
        record = None
        for row, evidence in members:
            if row.product_id:
                continue
            row.attributes = {**row.attributes, SOURCE_SCOPE: scope}
            row.save(update_fields=["attributes"])
            _validate_pair(row, product, cluster=False)
            decision = _record(
                row,
                product,
                method="catalog",
                decision="create" if created else "match",
                reason="verified_marketplace_option",
                evidence={"source_option": evidence, "global_identity": False},
                human=False,
            )
            created = False
            if row.pk == seed.pk:
                record = decision
        return record
