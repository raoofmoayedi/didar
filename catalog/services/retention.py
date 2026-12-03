"""Remove non-public catalog content, retaining evidence for displayed items."""

from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from catalog.models import (
    CatalogProduct,
    MatchDecision,
    MatchLabel,
    Offer,
    PageSnapshot,
    PriceRecord,
    ProductFamily,
    Report,
    RetailerProductPage,
    RetailerVariant,
    ReviewTask,
    Source,
)
from catalog.services.observed_pricing import observed_price_quotes, public_observed_offers
from catalog.services.visibility import compatible_authenticity, live_offers, live_products


def _delete_history(queryset):
    # Administrative retention is the narrowly scoped exception to the
    # append-only evidence contract. Normal history mutation APIs remain locked.
    return models.QuerySet._raw_delete(queryset, queryset.db)


@transaction.atomic
def prune_hidden_catalog(*, apply=False):
    """Use actual public catalog policy, never a user's transient search filters.

    Keep searchable unlinked offers and the history of retained products.
    Do not run while a leased crawler is updating its catalog.
    """
    if apply:
        leases = list(
            Source.objects.select_for_update()
            .order_by("pk")
            .values_list("crawl_lease_expires_at", flat=True)
        )
        if any(expires and expires > timezone.now() for expires in leases):
            return {"status": "busy", "removed": {}}
        # Serialize with matching, which locks variants before their products.
        list(RetailerVariant.objects.select_for_update().order_by("pk").values_list("pk", flat=True))
        list(CatalogProduct.objects.select_for_update().order_by("pk").values_list("pk", flat=True))

    public_rows = list(
        public_observed_offers()
        .order_by()
        .values_list("pk", "variant_id", "variant__product_id", "variant__page_id")
    )
    keep_offers = {pk for pk, _, _, _ in public_rows}
    keep_variants = {pk for _, pk, _, _ in public_rows}
    keep_products = {pk for _, _, pk, _ in public_rows if pk is not None}

    # Some older canonical products still have a public provisional quote from
    # a newer, unlinked revision. Keep those legitimate product detail pages.
    unlinked_pages = {page for _, _, product, page in public_rows if product is None}
    if unlinked_pages:
        prior = (
            RetailerVariant.objects.filter(
                page_id__in=unlinked_pages, is_current=False, product__isnull=False
            )
            .order_by()
            .values("product_id")
        )
        candidates = CatalogProduct.objects.filter(live_products(), is_active=True, pk__in=prior)
        candidates = candidates.exclude(pk__in=keep_products)
        keep_products.update(
            pk for pk, quotes in observed_price_quotes(candidates).items() if quotes
        )
        # Preserve the recorded lineage required to resolve those public
        # provisional quotes, even if an old revision no longer has an offer.
        keep_variants.update(
            RetailerVariant.objects.filter(
                page_id__in=unlinked_pages, is_current=False, product_id__in=keep_products
            ).values_list("pk", flat=True)
        )

    # Historical revisions, including a now-unpriced merchant in a retained
    # product, can still contribute to its price chart. Preserve that evidence.
    historical_rows = (
        Offer.objects.filter(
            live_offers(),
            compatible_authenticity(),
            variant__product_id__in=keep_products,
        )
        .filter(Q(variant__is_current=False) | Q(observations__price_toman__gt=0))
        .exclude(pk__in=keep_offers)
        .order_by()
        .values_list("pk", "variant_id")
        .distinct()
    )
    for offer_id, variant_id in historical_rows:
        keep_offers.add(offer_id)
        keep_variants.add(variant_id)

    offers = Offer.objects.exclude(pk__in=keep_offers)
    variants = RetailerVariant.objects.exclude(pk__in=keep_variants)
    products = CatalogProduct.objects.exclude(pk__in=keep_products)
    observations = PriceRecord.objects.filter(offer_id__in=offers.values("pk"))
    snapshots = PageSnapshot.objects.exclude(
        pk__in=PriceRecord.objects.filter(offer_id__in=keep_offers, snapshot__isnull=False)
        .order_by()
        .values("snapshot_id")
    )
    pages = RetailerProductPage.objects.exclude(
        pk__in=RetailerVariant.objects.filter(pk__in=keep_variants).values("page_id")
    ).exclude(pk__in=PageSnapshot.objects.exclude(pk__in=snapshots.values("pk")).values("page_id"))
    families = ProductFamily.objects.exclude(
        pk__in=CatalogProduct.objects.filter(pk__in=keep_products, family__isnull=False).values(
            "family_id"
        )
    )
    decisions = MatchDecision.objects.filter(
        Q(variant_id__in=variants.values("pk"))
        | Q(product_id__in=products.values("pk"))
        | Q(previous_product_id__in=products.values("pk"))
    )
    labels = MatchLabel.objects.filter(
        Q(variant_id__in=variants.values("pk"))
        | Q(product_id__in=products.values("pk"))
        | Q(decision_id__in=decisions.values("pk"))
    )
    reviews = ReviewTask.objects.filter(
        Q(variant_id__in=variants.values("pk")) | Q(suggested_product_id__in=products.values("pk"))
    )
    targets = {
        "products": products,
        "variants": variants,
        "offers": offers,
        "pages": pages,
        "snapshots": snapshots,
        "price_observations": observations,
        "match_decisions": decisions,
        "match_labels": labels,
        "review_tasks": reviews,
        "families": families,
    }
    result = {
        "status": "applied" if apply else "preview",
        "removed": {name: rows.count() for name, rows in targets.items()},
        "remaining": {
            "products": len(keep_products),
            "variants": len(keep_variants),
            "offers": len(keep_offers),
            "public_offers": len(public_rows),
        },
    }
    if not apply:
        return result

    # Foreign-key order matters: historical evidence uses PROTECT. Snapshot
    # selection is based on surviving observations, including shared pages.
    labels.delete()
    reviews.delete()
    _delete_history(decisions)
    _delete_history(observations)
    offers.delete()
    variants.delete()
    _delete_history(snapshots)
    pages.delete()
    # Keep user-submitted reports even if their catalog target is retired.
    Report.objects.filter(product_id__in=products.values("pk")).update(product=None)
    products.delete()
    families.delete()
    return result
