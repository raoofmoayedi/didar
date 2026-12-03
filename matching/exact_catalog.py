"""Evidence-bound cataloging of exact, orderable variants from selected sources."""

from difflib import SequenceMatcher

from django.core.exceptions import ValidationError
from django.db import transaction

from catalog.colors import normalize_color
from catalog.comparison_identity import (
    NON_IPHONE_PHONE_COMPARISON_CONTRACT,
    ORDINARY_PACKAGE_CONTRACTS,
    PACKAGE_REQUIRED_COMPARISON_CONTRACT,
    canonical_attributes,
    catalog_identity,
    comparison_identity,
    compatible_catalog_member,
    is_comparison_catalog,
    normalize_package_signature,
    normalize_package_type,
)
from catalog.exact_identity import EXACT_CONTRACT
from catalog.models import CatalogProduct, RetailerVariant
from catalog.profiles import UNKNOWN, normalize_brand, normalize_gtin, normalize_text
from ingestion.macbook_evidence import selected_macbook_facts
from ingestion.retailer_claims import explicit_package
from matching.deterministic_evidence import label_mapping_candidates, recovery_candidates
from matching.evidence import (
    evidence_snapshot_for_variant,
    selected_scope_gaps,
    source_evidence_context,
)
from matching.features import hard_conflicts, retrieve_candidates

PUBLIC_ADAPTERS = {"technolife", "farnaa", "phone-jsonld", "jsonld", "clothing", "modiseh"}
TRUSTED_CATALOG_ADAPTERS = {"technolife", "farnaa", "phone-jsonld"}


def exact_identity_for(entity):
    return comparison_identity(
        entity.category.slug, entity.brand, entity.model, entity.attributes, title=entity.title
    )


def _source_proof(variant, identity=None):
    """A matching key must describe the exact observed SKU, not another page option."""
    source = variant.page.source
    if source.adapter not in PUBLIC_ADAPTERS or not source.enabled or not source.store.is_active:
        return None
    linked = evidence_snapshot_for_variant(variant)
    if linked["status"] != "linked":
        return None
    provenance = variant.attributes.get("source_identity")
    trusted = bool(
        source.adapter in TRUSTED_CATALOG_ADAPTERS
        and source.config.get("allow_structured_identity") is True
        and isinstance(provenance, dict)
        and provenance.get("adapter") == source.adapter
        and provenance.get("version") == 1
    )
    item = linked["item"]
    identity = identity or exact_identity_for(variant)
    gaps = selected_scope_gaps(variant, item, linked["snapshot"].raw_data)
    if (
        identity.contract in ORDINARY_PACKAGE_CONTRACTS
        and "package" not in identity.attributes
        and normalize_package_type(variant.attributes.get("package")) == "standard"
    ):
        gaps = [field for field in gaps if field != "package"]
    if (
        identity.contract == NON_IPHONE_PHONE_COMPARISON_CONTRACT
        and "registration" not in identity.attributes
    ):
        gaps = [field for field in gaps if field != "registration"]
    marked = bool(
        variant.attributes.get("identity_contract") == EXACT_CONTRACT
        and isinstance(item, dict)
        and item.get("_identity_evidence")
        and not gaps
    )
    if not (trusted or marked):
        return None
    # An alternative to an explicitly declared package MUST itself be from the
    # selected SKU. A valid barcode on a parent page or default quantity in
    # configuration cannot establish an orderable package.
    evidence = item.get("_identity_evidence") if isinstance(item, dict) else None
    evidence = evidence if isinstance(evidence, dict) else {}
    entity = item.get("_selected_entity", {}) if isinstance(item, dict) else {}
    if isinstance(entity, dict) and entity.get("unresolved_options"):
        return None

    def observed(field, normalize=lambda value: value):
        proof = evidence.get(field, {})
        return (
            field in identity.attributes
            and isinstance(proof, dict)
            and proof.get("status") == "observed"
            and normalize(proof.get("value")) == identity.attributes[field]
            and any(
                isinstance(row, dict)
                and row.get("source")
                and row["source"] != "record.attributes"
                and normalize(row.get("normalized")) == identity.attributes[field]
                for row in proof.get("observations", [])
            )
        )

    if identity.profile_identifier == "gtin" and not observed("gtin", normalize_gtin):
        return None
    if identity.profile_identifier == "part_number" and not observed("part_number", normalize_text):
        return None
    if identity.package_basis == "apple_retail_part":
        selected_title = entity.get("title", "") if isinstance(entity, dict) else ""
        title_facts, fact_source, fact_text = selected_macbook_facts(item)
        if (
            not marked
            or normalize_text(selected_title) != normalize_text(variant.title)
            or title_facts.get("part_number") != identity.model
            or title_facts.get("cpu") != identity.attributes["cpu"]
            or (
                fact_source == "schema.product.description"
                and any(
                    title_facts.get(field) != identity.attributes.get(field)
                    for field in ("ram_gb", "storage_gb")
                )
            )
        ):
            return None
        _, title_package = explicit_package({}, fact_text, identity.model)
        if title_package["status"] in {"ambiguous", "conflict"}:
            return None
    if identity.package_basis == "declared" and not observed("package", normalize_package_type):
        return None
    if identity.package_basis == "contents" and not observed(
        "package_signature", normalize_package_signature
    ):
        return None
    if identity.package_basis == "gtin":
        if not observed("gtin", normalize_gtin):
            return None
    if identity.package_basis == "ordinary" or (
        identity.package_basis == "gtin"
        and identity.contract in {PACKAGE_REQUIRED_COMPARISON_CONTRACT, *ORDINARY_PACKAGE_CONTRACTS}
    ):
        # Absence of a retail-box label is permitted, but an ambiguous seller
        # bundle or conflicting composition still needs independent proof.
        raw = linked["snapshot"].raw_data
        retailer = raw.get("_retailer_evidence")
        fields = retailer.get("field_evidence") if isinstance(retailer, dict) else None
        package = fields.get("package") if isinstance(fields, dict) else None
        _, title_package = explicit_package({}, variant.title, variant.model)
        if title_package["status"] == "ambiguous" or (
            isinstance(package, dict) and package.get("status") in {"ambiguous", "conflict"}
        ):
            return None
    if identity.package_basis == "single_article" and not (
        observed("pack_count")
        and any(observed(field) for field in ("article_number", "style_code", "part_number"))
    ):
        return None
    return {
        **source_evidence_context(variant, linked=linked),
        "trusted_source": trusted and identity.package_basis != "apple_retail_part",
        "package_basis": identity.package_basis,
    }


def _candidate_rows(variant, identity):
    return (
        RetailerVariant.objects.filter(
            category_id=variant.category_id,
            brand__iexact=identity.brand,
            model__iexact=identity.model,
            is_current=True,
            human_verified=False,
            product__isnull=True,
            status__in=("unmatched", "review"),
            page__source__enabled=True,
            page__source__store__is_active=True,
            page__source__store__is_demo=False,
        )
        .select_related("category", "page__source__store")
        .order_by("pk")
    )


def _exact_peers(variant, identity):
    peers = []
    for peer in _candidate_rows(variant, identity)[:2000]:
        if exact_identity_for(peer).key == identity.key and _source_proof(peer):
            peers.append(peer.pk)
    return peers


def _catalog_candidates(variant, identity):
    """Find exact canonical products, including complete legacy records needing review."""
    products = CatalogProduct.objects.filter(
        category_id=variant.category_id,
        brand__iexact=identity.brand,
        model__iexact=identity.model,
        is_active=True,
        is_demo=False,
    ).select_related("category")
    matches = []
    from catalog.source_scope import is_source_scoped

    for product in products:
        if is_source_scoped(product):
            continue
        if exact_identity_for(product).key == identity.key:
            matches.append(product)
            continue
        if identity.category == "clothing":
            # A historical color spelling can identify the same option. Keep
            # the recorded key immutable and route that candidate for review.
            attributes = {
                **product.attributes,
                "colorway": normalize_color(product.attributes.get("colorway")),
            }
            equivalent = comparison_identity(
                product.category.slug, product.brand, product.model, attributes
            )
            if equivalent.eligible and equivalent.key == identity.key:
                matches.append(product)
    return matches


def _usable_canonical(product, variant, identity):
    """Reuse a still-valid exact-v2 canonical without changing its stored key."""
    if not product.is_active or product.is_demo:
        return False
    if product.attributes.get("identity_contract") != EXACT_CONTRACT:
        return False
    if exact_identity_for(product).key != identity.key:
        return False
    return compatible_catalog_member(product, variant)


def _source_review_candidates(variant):
    """Retrieve plausible unmerged variants across sellers for human review."""
    brand, model = normalize_brand(variant.brand), normalize_text(variant.model)
    if brand in UNKNOWN or model in UNKNOWN:
        return []
    rows = (
        RetailerVariant.objects.filter(
            category_id=variant.category_id,
            brand__iexact=brand,
            is_current=True,
            page__source__enabled=True,
            page__source__store__is_active=True,
            page__source__store__is_demo=False,
        )
        .exclude(page__source__store_id=variant.page.source.store_id)
        .exclude(status="rejected")
        .select_related("category", "page__source__store")
        .order_by("pk")[:500]
    )
    ranked = []
    for candidate in rows:
        try:
            conflicts = hard_conflicts(variant, candidate)
        except (TypeError, ValueError):
            continue
        if set(conflicts) - {"model"}:
            continue
        similarity = SequenceMatcher(None, model, normalize_text(candidate.model)).ratio()
        if similarity >= 0.75:
            ranked.append((similarity, candidate))
    ranked.sort(key=lambda item: (-item[0], item[1].pk))
    return [item[1] for item in ranked[:8]]


def _review_suggestion(variant, identity, evidence):
    """Recover literal evidence and rank review candidates without any provider."""
    if identity.missing:
        recovery = recovery_candidates(variant, identity.missing)
        if recovery["fields"]:
            evidence["deterministic_recovery"] = recovery
        extracted = set(recovery["fields"])
        remaining = set(identity.missing) - extracted
        if extracted & {"article_number", "style_code", "part_number", "gtin"}:
            remaining.discard("article_identifier")
        if extracted & {"size_range", "measurements"}:
            remaining.discard("free_size_evidence")
        if remaining:
            mappings = label_mapping_candidates(variant, sorted(remaining))
            if mappings["mappings"]:
                evidence["label_mapping_candidates"] = mappings
    # Similarity orders suggestions for inspection, never authorizes a merge.
    candidates = []
    for candidate in retrieve_candidates(variant, limit=8):
        try:
            if not candidate.is_demo and not hard_conflicts(variant, candidate):
                candidates.append(candidate)
        except (TypeError, ValueError):
            continue
    if not candidates:
        source_candidates = _source_review_candidates(variant)
        if source_candidates:
            evidence["source_variant_candidates"] = [
                {"variant_id": row.pk, "title": row.title, "store_id": row.page.source.store_id}
                for row in source_candidates
            ]
        return None
    return candidates[0]


def match_exact_live(variant, expected, *, use_llm=False, full_llm_analysis=False):
    from matching.services import _review

    identity = exact_identity_for(variant)
    evidence = {
        "policy": identity.contract,
        "matching_method": "deterministic",
        "missing": list(identity.missing),
        "errors": list(identity.errors),
        "exact_key": identity.key,
        "identity_fields": sorted(identity.discriminators),
        "supplementary_fields": sorted(identity.supplementary),
        "package_basis": identity.package_basis,
        "profile_identifier": identity.profile_identifier,
    }
    # Legacy keyword arguments are accepted for compatibility, but matching
    # never consults a model, including when either argument is true.
    if not identity.eligible:
        if not identity.errors:
            from matching.source_groups import match_source_group

            if grouped := match_source_group(variant, expected):
                return grouped
        suggested = _review_suggestion(variant, identity, evidence)
        return _review(
            variant, "exact_identity_incomplete", evidence, suggested=suggested, expected=expected
        )
    proof = _source_proof(variant)
    if proof is None:
        from matching.source_groups import match_source_group

        if grouped := match_source_group(variant, expected):
            return grouped
        suggested = _review_suggestion(variant, identity, evidence)
        return _review(
            variant,
            "exact_source_evidence_missing",
            evidence,
            suggested=suggested,
            expected=expected,
        )
    evidence["source_evidence"] = proof
    peers = _exact_peers(variant, identity)
    products = _catalog_candidates(variant, identity)
    if len(products) > 1 or any(not _usable_canonical(p, variant, identity) for p in products):
        evidence["candidate_ids"] = [p.pk for p in products]
        return _review(
            variant,
            "exact_canonical_reverification",
            evidence,
            suggested=products[0] if len(products) == 1 else None,
            expected=expected,
        )
    return _commit_exact_group(variant, identity, peers, products, expected, evidence)


def _commit_exact_group(variant, identity, peer_ids, products, expected, evidence):
    from matching.services import (
        _catalog_product,
        _latest_human_record,
        _record,
        _review,
        _signature,
        _validate_cluster,
        _validate_pair,
    )

    # All contenders lock the same sorted row IDs before the canonical row.
    ids = sorted({variant.pk, *peer_ids})
    with transaction.atomic():
        locked_rows = list(
            RetailerVariant.objects.select_for_update(of=("self",))
            .filter(pk__in=ids)
            .select_related("category", "page__source__store")
            .order_by("pk")
        )
        locked = next(row for row in locked_rows if row.pk == variant.pk)
        if locked.human_verified:
            return _latest_human_record(locked)
        if not locked.is_current or _signature(locked) != expected:
            raise ValidationError("Source variant changed during exact matching.")
        if exact_identity_for(locked).key != identity.key or not _source_proof(locked):
            raise ValidationError("Exact source evidence changed during matching.")

        members, member_proofs = [], {}
        for row in locked_rows:
            if (
                not row.is_current
                or row.human_verified
                or row.product_id
                or row.status not in {"unmatched", "review"}
                or row.reviews.filter(status="deferred").exists()
                or exact_identity_for(row).key != identity.key
            ):
                continue
            row_proof = _source_proof(row)
            if row_proof is not None:
                members.append(row)
                member_proofs[row.pk] = row_proof

        if locked.pk not in member_proofs:
            return _review(locked, "exact_source_evidence_missing", evidence, expected=expected)
        stores = {row.page.source.store_id for row in members}
        evidence["exact_peer_ids"] = [row.pk for row in members]
        evidence["independent_store_count"] = len(stores)
        # An already confirmed exact-v2 product may retain its historical key.
        target_key = products[0].identity_key if products else identity.key
        existing = (
            CatalogProduct.objects.select_for_update(of=("self",))
            .filter(identity_key=target_key)
            .select_related("category")
            .first()
        )
        if existing is None and products:
            return _review(locked, "exact_canonical_reverification", evidence, expected=expected)
        if existing is not None and not _usable_canonical(existing, locked, identity):
            return _review(locked, "exact_canonical_conflict", evidence, expected=expected)
        if existing is not None and (
            existing.identity_key != identity.key or identity.package_basis == "apple_retail_part"
        ):
            members = [row for row in members if compatible_catalog_member(existing, row)]
            evidence["exact_peer_ids"] = [row.pk for row in members]
            evidence["independent_store_count"] = len({row.page.source.store_id for row in members})
        attrs = canonical_attributes(identity, [exact_identity_for(row) for row in members])
        product = existing or CatalogProduct(
            category=locked.category,
            brand=identity.brand,
            model=identity.model,
            title=locked.title[:255],
            attributes=attrs,
            identity_key=identity.key,
            is_demo=False,
        )
        existing_members = (
            list(product.variants.filter(is_current=True).select_related("category"))
            if existing
            else []
        )
        if (
            not product.is_active
            or product.is_demo
            or not _usable_canonical(product, locked, identity)
        ):
            return _review(locked, "exact_canonical_conflict", evidence, expected=expected)

        # Validate the whole cohort BEFORE creating a canonical row. In
        # particular a missing descriptive field must not bridge two different
        # observed values, even though it does not enter the comparison hash.
        try:
            _validate_cluster([product, *existing_members, *members])
            for member in members:
                _validate_pair(member, product, cluster=False)
        except (ValidationError, ValueError, TypeError) as error:
            evidence["group_conflict"] = str(error)
            return _review(locked, "exact_canonical_conflict", evidence, expected=expected)

        if existing is None:
            product, created = _catalog_product(
                locked, identity.brand, identity.model, attrs, identity.key
            )
        else:
            created = False
        # A concurrent transaction can have created this key after the initial
        # lookup. Recheck its locked state and all members before linking.
        if not created:
            try:
                _validate_cluster([product, *product.variants.filter(is_current=True), *members])
                for member in members:
                    _validate_pair(member, product, cluster=False)
            except (ValidationError, ValueError, TypeError) as error:
                evidence["group_conflict"] = str(error)
                return _review(locked, "exact_canonical_conflict", evidence, expected=expected)
            if not _usable_canonical(product, locked, identity):
                return _review(
                    locked, "exact_canonical_reverification", evidence, expected=expected
                )
            if is_comparison_catalog(product):
                enriched = canonical_attributes(
                    catalog_identity(product),
                    [catalog_identity(product, row) for row in (*existing_members, *members)],
                )
                if enriched != product.attributes:
                    product.attributes = enriched
                    product.save(update_fields=["attributes"])
        decisions = {}
        for index, member in enumerate(members):
            member_evidence = {**evidence, "source_evidence": member_proofs[member.pk]}
            if member.pk != locked.pk:
                # A peer can be cataloged atomically by exact evidence, but an
                # audit quote from the initiating SKU is not that peer's quote.
                member_evidence = {
                    key: value
                    for key, value in member_evidence.items()
                    if key
                    not in {
                        "deterministic_recovery",
                        "source_variant_candidates",
                        "label_mapping_candidates",
                        "identity_fields",
                        "supplementary_fields",
                    }
                }
                peer_identity = exact_identity_for(member)
                member_evidence["identity_fields"] = sorted(peer_identity.discriminators)
                member_evidence["supplementary_fields"] = sorted(peer_identity.supplementary)
            decisions[member.pk] = _record(
                member,
                product,
                method="catalog",
                decision="create" if created and index == 0 else "match",
                reason="exact_source_identity",
                human=False,
                evidence=member_evidence,
                version=identity.contract,
            )
        return decisions[locked.pk]
