import hashlib
import json
import logging
from datetime import timedelta

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from catalog.colors import normalize_color
from catalog.macbook import macbook_finishes
from catalog.models import (
    CatalogProduct,
    Category,
    CrawlRun,
    MatchLabel,
    Offer,
    PageSnapshot,
    PriceRecord,
    RetailerProductPage,
    RetailerVariant,
    ReviewTask,
    Source,
)
from catalog.profiles import (
    EXACT_CONTRACT,
    identity_key,
    normalize_brand,
    normalize_text,
)
from catalog.services.visibility import category_price_floors
from catalog.source_scope import SOURCE_SCOPE, is_source_scoped

from .crawl_window import CrawlWindowClosed, crawl_window_open
from .crawlers import CrawlerRegistry
from .deterministic_claims import materialize_selected_claims
from .existing_refresh import existing_refresh_scope, failed_refresh_delay
from .http import CrawlError, validate_source_url
from .identity_evidence import (
    PUBLIC_IDENTITY_SCOPE,
    SELECTED_CLAIM_POLICY,
    snapshot_identity_evidence,
    source_identity_attributes,
)
from .leases import CrawlLeaseLost, assert_crawl_lease
from .macbook_evidence import materialize_macbook_identity
from .money import RecordError, parse_money, price_terms
from .product_images import cache_source_images
from .source_scope import source_scope_for_record
from .watch_evidence import WATCH_EVIDENCE_ADAPTERS, materialize_watch_identity

logger = logging.getLogger(__name__)


def _json(value):
    return json.dumps(
        value, cls=DjangoJSONEncoder, ensure_ascii=False, sort_keys=True, allow_nan=False
    )


def _hash(value):
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _text(value, field, maximum, *, required=False):
    if value is None:
        value = ""
    if not isinstance(value, (str, int)):
        raise RecordError(f"{field} must be text")
    value = str(value).strip()
    if required and not value:
        raise RecordError(f"{field} is required")
    if len(value) > maximum:
        raise RecordError(f"{field} exceeds {maximum} characters")
    return value


def _availability(value):
    value = str(value or "unknown").strip().lower().rsplit("/", 1)[-1].replace("_", "")
    return {
        "instock": "in_stock",
        "موجود": "in_stock",
        "available": "in_stock",
        "outofstock": "out_of_stock",
        "ناموجود": "out_of_stock",
        "soldout": "out_of_stock",
        "preorder": "preorder",
        "presale": "preorder",
        "backorder": "preorder",
        "discontinued": "discontinued",
    }.get(value, "unknown")


def _condition(value):
    value = str(value or "unknown").strip().lower().rsplit("/", 1)[-1]
    return {
        "new": "new",
        "newcondition": "new",
        "نو": "new",
        "used": "used",
        "usedcondition": "used",
        "کارکرده": "used",
        "refurbished": "refurbished",
        "refurbishedcondition": "refurbished",
        "open_box": "open_box",
        "openbox": "open_box",
        "جعبه باز": "open_box",
    }.get(value, "unknown")


def _prepare(source, record):
    if not isinstance(record, dict):
        raise RecordError("A record must be an object")
    raw = json.loads(_json(record))
    url = _text(record.get("url"), "url", 1000, required=True)
    # Imports also must use the declared store origin, without making DNS requests.
    validate_source_url(source, url, resolve=False)
    page_data = {
        "external_id": _text(record.get("external_id") or url, "external_id", 200, required=True),
        "url": url,
        "title": _text(record.get("title"), "title", 500, required=True),
    }
    categories = {}
    common_attrs = record.get("attributes") or {}
    if not isinstance(common_attrs, dict):
        raise RecordError("attributes must be an object")
    variants = record.get("variants", [record])
    if not isinstance(variants, list) or not variants:
        raise RecordError("variants must be a nonempty list")
    prepared = []
    prepared_raw_items = []
    seen_ids = set()
    public_identity = record.get("_identity_source_scope") == PUBLIC_IDENTITY_SCOPE
    raw_items = raw.get("variants", [raw])
    for index, item in enumerate(variants):
        if not isinstance(item, dict):
            raise RecordError("Each variant must be an object")
        category_slug = _text(
            item.get("category", record.get("category")), "category", 50, required=True
        )
        if category_slug == "clothing" and not settings.CATALOG_CLOTHING_ENABLED:
            continue
        if category_slug == "camera" and not settings.CATALOG_CAMERA_ENABLED:
            continue
        if (
            settings.CATALOG_ADMISSION_ENABLED
            and category_slug == "network"
            and not settings.CATALOG_NETWORK_ENABLED
        ):
            continue
        if category_slug not in categories:
            try:
                categories[category_slug] = Category.objects.get(slug=category_slug)
            except Category.DoesNotExist as exc:
                raise RecordError(f"Unknown category: {category_slug}") from exc
        category = categories[category_slug]
        brand = normalize_brand(_text(item.get("brand", record.get("brand")), "brand", 100))
        if public_identity:
            materialize_macbook_identity(raw, raw_items[index], category_slug)
            if category_slug == "watch":
                materialize_watch_identity(raw, raw_items[index], source)
        model = normalize_text(
            _text(raw_items[index].get("model", record.get("model")), "model", 150)
        )
        external_id = _text(
            item.get("external_id", "default"), "variant external_id", 200, required=True
        )
        if external_id in seen_ids:
            raise RecordError(f"Duplicate variant external_id: {external_id}")
        seen_ids.add(external_id)
        attrs = item.get("attributes") or {}
        if not isinstance(attrs, dict):
            raise RecordError("Variant attributes must be an object")
        if public_identity:
            materialize_selected_claims(category_slug, raw_items[index], source.config)
        if raw_items[index].get("_selected_identity") or item.get("_color_evidence"):
            raw_items[index]["_selected_claim_policy"] = SELECTED_CLAIM_POLICY
        attributes, identity_evidence = source_identity_attributes(
            category_slug,
            raw,
            raw_items[index],
            enrich=public_identity
            or bool(raw_items[index].get("_selected_identity"))
            or attrs.get("identity_contract") == EXACT_CONTRACT
            or common_attrs.get("identity_contract") == EXACT_CONTRACT,
        )
        attributes.pop("replayed_from_variant", None)
        attributes.pop("macbook_retail_unit", None)
        attributes.pop("macbook_finish", None)
        attributes.pop("macbook_finish_conflict", None)
        selected = raw_items[index]
        if selected.get("_model_evidence", {}).get("kind") in {
            "selected_title_part",
            "selected_description_part",
        }:
            attributes["macbook_retail_unit"] = True
            color_claim = selected.get("_color_evidence") or {}
            if color_claim.get("status") == "observed":
                finishes = macbook_finishes(color_claim.get("value"))
                if len(finishes) == 1:
                    attributes["macbook_finish"] = finishes.pop()
                elif finishes:
                    attributes["macbook_finish_conflict"] = True
            elif color_claim.get("status") == "conflict":
                attributes["macbook_finish_conflict"] = True
        if attributes.get("identity_contract") == EXACT_CONTRACT:
            raw_items[index]["_identity_contract"] = EXACT_CONTRACT
            raw_items[index]["_identity_evidence"] = identity_evidence
        identity = identity_key(category_slug, brand, model, attributes)
        color = normalize_color(_text(item.get("color"), "color", 60))
        selected_color = item.get("_color_evidence")
        if isinstance(selected_color, dict) and selected_color.get("status") == "conflict":
            color = ""
        if category_slug == "clothing":
            colorway = identity_evidence.get("colorway", {})
            if colorway.get("status") == "conflict":
                color = ""
            elif colorway.get("status") == "observed" and not color:
                color = normalize_color(colorway["value"])
        variant_data = {
            "external_id": external_id,
            "category": category,
            "title": _text(
                item.get("title") or page_data["title"], "variant title", 500, required=True
            ),
            "brand": brand,
            "model": model,
            "attributes": attributes,
            "image_url": _text(item.get("image_url") or record.get("image_url"), "image_url", 500),
            "image_color_confirmed": bool(
                item.get("_image_color_confirmed") is True
                and item.get("image_url")
                and color
                and item.get("color")
            ),
            "identity_hash": identity,
        }
        currency = item.get("currency", record.get("currency"))
        price, kind = price_terms(item.get("price"), currency, item.get("price_kind", "cash"))
        shipping = parse_money(item.get("shipping"), currency)
        registration = item.get("registration")
        connectivity = normalize_text(attributes.get("connectivity", ""))
        registry_required = category_slug == "phone" or (
            category_slug == "tablet"
            and connectivity not in {"wifi", "wi-fi", "wi fi", "wifi only"}
        )
        if attributes.get("identity_contract") == EXACT_CONTRACT:
            if "registration" in attributes.get("identity_conflicts", []):
                registration = "unknown"
            elif attributes.get("registration") in {"registered", "unregistered"}:
                registration = attributes["registration"]
        if public_identity and registry_required:
            registration_evidence = identity_evidence.get(
                "registration", {"status": "missing", "observations": []}
            )
            raw_items[index]["_registration_evidence"] = registration_evidence
            # A merchant-wide policy or inherited ProductGroup field is not an
            # observed registry status of this exact selected offer.
            registration = (
                registration_evidence["value"]
                if registration_evidence.get("status") == "observed"
                else "unknown"
            )
        if not registration:
            registration = "unknown" if registry_required else "not_applicable"
        offer_data = {
            "merchant_name": _text(item.get("marketplace_seller"), "marketplace seller", 150),
            "price_toman": price,
            "price_kind": kind,
            "shipping_toman": shipping,
            "availability": _availability(item.get("availability", "unknown")),
            "condition": _condition(item.get("condition", "unknown")),
            "color": color,
            "warranty": _text(item.get("warranty"), "warranty", 150),
            "registration": _text(registration, "registration", 30),
        }
        prepared.append((variant_data, offer_data))
        prepared_raw_items.append(raw_items[index])
    image_colors = {}
    for variant_data, offer_data in prepared:
        if variant_data["image_url"] and offer_data["color"]:
            image_colors.setdefault(variant_data["image_url"], set()).add(offer_data["color"])
    for index, (variant_data, offer_data) in enumerate(prepared):
        if (
            variant_data["image_color_confirmed"]
            and len(image_colors.get(variant_data["image_url"], ())) > 1
        ):
            variant_data["image_color_confirmed"] = False
            prepared_raw_items[index]["_image_color_verification"] = "shared_image_across_colors"
    return page_data, prepared, raw


def _observation_payload(offer_data):
    return {
        "price_toman": offer_data["price_toman"],
        "availability": offer_data["availability"],
        "conditions": {
            k: v
            for k, v in offer_data.items()
            if k not in {"price_toman", "availability", "merchant_name"}
        },
    }


def _check_observation(current, existing_offer, variant_data, offer_data, observed_at, *, replay):
    if replay is not None:
        watch_replay = replay.raw_data.get("category") == "watch"
        invalid_watch = (
            current is not None
            and watch_replay
            and (
                current.category.slug != "watch"
                or variant_data["category"].slug != "watch"
                or current.status == "rejected"
                or current.brand != variant_data["brand"]
                or current.model != variant_data["model"]
                or current.reviews.filter(status="deferred").exists()
                or MatchLabel.objects.filter(variant=current, is_active=True).exists()
            )
        )
        if (
            not current
            or not existing_offer
            or existing_offer.last_seen_at != observed_at
            or current.human_verified
            or current.product_id
            or invalid_watch
            or (
                not watch_replay and (current.brand != "apple" or current.category.slug != "laptop")
            )
            or current.page_id != replay.page_id
            or current.title != variant_data["title"]
            or current.image_url != variant_data["image_url"]
            or existing_offer.observations.order_by("-observed_at", "-pk")
            .values_list("snapshot_id", flat=True)
            .first()
            != replay.pk
            or any(getattr(existing_offer, field) != value for field, value in offer_data.items())
        ):
            raise RecordError(
                "Stored evidence no longer describes the current offer"
                if watch_replay
                else "Stored MacBook evidence no longer describes the current offer"
            )
        return
    if current is None:
        return
    if current.identity_hash != variant_data["identity_hash"]:
        cutoff = existing_offer.last_seen_at if existing_offer else current.page.last_seen_at
        if observed_at <= cutoff:
            raise RecordError(
                "An older or simultaneous observation cannot replace the current product identity"
            )
        return
    if existing_offer:
        event = existing_offer.observations.filter(observed_at=observed_at).first()
        if (
            event
            and observed_at >= existing_offer.last_seen_at
            and (
                current.attributes.get("identity_contract")
                != variant_data["attributes"].get("identity_contract")
            )
        ):
            raise RecordError("New identity evidence requires a newer observation time")
        if event and _observation_payload(offer_data) != {
            "price_toman": event.price_toman,
            "availability": event.availability,
            "conditions": event.conditions,
        }:
            raise RecordError(
                "Conflicting observations have the same timestamp; supply a new observation time"
            )


def _admit_catalog_variants(source, page_data, prepared):
    if not settings.CATALOG_ADMISSION_ENABLED:
        return prepared
    if not source.enabled or not source.store.is_active or (
        source.store.is_demo and not settings.CATALOG_DEMO_ENABLED
    ):
        return []
    floors = category_price_floors()
    excluded = {
        variant["external_id"]
        for variant, offer in prepared
        if not offer["price_toman"]
        or offer["price_toman"] < floors.get(variant["category"].slug, 0)
    }
    if not excluded:
        return prepared
    # Never add a new invisible SKU. Existing SKUs must still record a genuine
    # price drop or withdrawal rather than continue advertising their old price.
    # The background retention task removes their now-invisible records.
    existing = set(
        RetailerVariant.objects.filter(
            page__source=source,
            page__external_id=page_data["external_id"],
            external_id__in=excluded,
            is_current=True,
        ).values_list("external_id", flat=True)
    )
    return [
        (variant, offer)
        for variant, offer in prepared
        if variant["external_id"] not in excluded - existing
    ]


def ingest_record(source, record, *, observed_at=None, dry_run=False, replay_snapshot_id=None):
    """Ingest one page atomically and return its current RetailerVariant instances.

    Dry-run performs validation and returns unsaved previews (``pk is None``).
    Identical consecutive states deduplicate observations when no observation time
    is supplied. Explicit times identify imported measurement events. Price/state
    transitions always append observations; past measurements are never changed.
    """
    explicit_time = observed_at is not None
    replay = None
    if replay_snapshot_id is not None:
        replay = PageSnapshot.objects.filter(pk=replay_snapshot_id, page__source=source).first()
        watch_replay = (
            record.get("category") == "watch" and source.adapter in WATCH_EVIDENCE_ADAPTERS
        )
        if (
            not explicit_time
            or (source.adapter != "jsonld" and not watch_replay)
            or not replay
            or replay.raw_data != record
        ):
            raise RecordError("Reprocessing requires the original stored JSON-LD record")
    observed_at = observed_at or timezone.now()
    if timezone.is_naive(observed_at):
        raise RecordError("observed_at must include a timezone")
    if observed_at > timezone.now() + timedelta(minutes=5):
        raise RecordError("observed_at cannot be in the future")
    page_data, prepared, raw = _prepare(source, record)
    if not prepared:
        return []
    if dry_run:
        prepared = _admit_catalog_variants(source, page_data, prepared)
        page = RetailerProductPage(source=source, **page_data, last_seen_at=observed_at)
        result = []
        for variant_data, offer_data in prepared:
            current = (
                RetailerVariant.objects.filter(
                    page__source=source,
                    page__external_id=page_data["external_id"],
                    external_id=variant_data["external_id"],
                    is_current=True,
                )
                .select_related("page")
                .first()
            )
            offer = current.offers.filter(seller=source.store).first() if current else None
            _check_observation(current, offer, variant_data, offer_data, observed_at, replay=replay)
            variant = RetailerVariant(page=page, **variant_data)
            variant.preview_offer = offer_data
            result.append(variant)
        return result
    with transaction.atomic():
        # Serialize imports for one source, including initial page creation.
        locked_source = Source.objects.select_for_update().get(pk=source.pk)
        if getattr(source, "_crawl_lease_token", None):
            assert_crawl_lease(locked_source, source._crawl_lease_token)
        prepared = _admit_catalog_variants(locked_source, page_data, prepared)
        if not prepared:
            return []
        page, _ = RetailerProductPage.objects.get_or_create(
            source=source,
            external_id=page_data["external_id"],
            defaults={**page_data, "last_seen_at": observed_at},
        )
        watch_replay = replay is not None and record.get("category") == "watch"
        if watch_replay and set(
            page.variants.filter(is_current=True).values_list("external_id", flat=True)
        ) != {v["external_id"] for v, _ in prepared}:
            raise RecordError("Watch replay must preserve the complete current SKU set")
        if observed_at >= page.last_seen_at:
            page.url = page_data["url"]
            page.title = page_data["title"]
            page.last_seen_at = observed_at
            page.save(update_fields=["url", "title", "last_seen_at"])
        snapshot, _ = PageSnapshot.objects.get_or_create(
            page=page,
            content_hash=_hash(raw),
            defaults={
                "raw_data": raw,
                "fetched_at": observed_at,
                "parser_version": str(record.get("_parser_version", "record-1"))[:40],
            },
        )
        result = []
        selected_items = {
            str(item.get("external_id", "default")).strip(): item
            for item in raw.get("variants", [raw])
        }
        for variant_data, offer_data in prepared:
            variant_data["attributes"].pop(SOURCE_SCOPE, None)
            certificate = source_scope_for_record(
                page, variant_data, offer_data, raw,
                selected_items.get(variant_data["external_id"]),
            )
            if certificate:
                variant_data["attributes"][SOURCE_SCOPE] = certificate
            revisions = RetailerVariant.objects.select_for_update().filter(
                page=page, external_id=variant_data["external_id"]
            )
            current = revisions.filter(is_current=True).order_by("-revision").first()
            existing_offer = current.offers.filter(seller=source.store).first() if current else None
            _check_observation(
                current, existing_offer, variant_data, offer_data, observed_at, replay=replay
            )
            new_watch_proof = watch_replay and snapshot_identity_evidence(
                raw, variant_data["external_id"]
            ) != snapshot_identity_evidence(replay.raw_data, variant_data["external_id"])
            scope_changed = bool(
                current and current.product_id and is_source_scoped(current.product)
                and current.product.attributes.get(SOURCE_SCOPE) != certificate
            )
            if scope_changed and observed_at <= (
                existing_offer.last_seen_at if existing_offer else current.page.last_seen_at
            ):
                raise RecordError("A marketplace option change requires a newer observation")
            if current and (
                current.identity_hash != variant_data["identity_hash"] or new_watch_proof or scope_changed
            ):
                if replay is not None:
                    variant_data["attributes"]["replayed_from_variant"] = current.pk
                current.is_current = False
                current.save(update_fields=["is_current"])
                current.offers.update(availability="discontinued")
                ReviewTask.objects.filter(
                    variant=current, status__in=["pending", "deferred"]
                ).update(status="superseded", resolved_at=observed_at)
                current = None
            if current is None:
                last_revision = (
                    revisions.order_by("-revision").values_list("revision", flat=True).first() or 0
                )
                current = RetailerVariant.objects.create(
                    page=page, revision=last_revision + 1, **variant_data
                )
                current._ingestion_created = True
            else:
                if existing_offer is None or observed_at >= existing_offer.last_seen_at:
                    old_image = current.image_url
                    if current.product_id and not current.attributes.get("macbook_retail_unit"):
                        variant_data["attributes"].pop("macbook_retail_unit", None)
                    if replayed_from := current.attributes.get("replayed_from_variant"):
                        variant_data["attributes"]["replayed_from_variant"] = replayed_from
                    for field, value in variant_data.items():
                        setattr(current, field, value)
                    # Backfilled evidence must not regress current display metadata.
                    current.save(update_fields=list(variant_data))
                    # Refresh a source-owned catalog photo without replacing a curated
                    # photo or one selected from another merchant. Blank/backfilled
                    # source metadata must never erase a working catalog image.
                    if current.product_id and current.image_url:
                        CatalogProduct.objects.filter(pk=current.product_id).filter(
                            Q(image_url=old_image) | Q(image_url="")
                        ).exclude(image_url=current.image_url).update(
                            image_url=current.image_url, updated_at=timezone.now()
                        )
                current._ingestion_created = False
            offer, created = Offer.objects.get_or_create(
                variant=current,
                seller=source.store,
                defaults={**offer_data, "last_seen_at": observed_at},
            )
            if not created and observed_at >= offer.last_seen_at:
                for field, value in offer_data.items():
                    setattr(offer, field, value)
                offer.last_seen_at = observed_at
                offer.save(update_fields=[*offer_data, "last_seen_at"])
            payload = _observation_payload(offer_data)
            latest = offer.observations.order_by("-observed_at", "-pk").first()
            latest_payload = (
                None
                if latest is None
                else {
                    "price_toman": latest.price_toman,
                    "availability": latest.availability,
                    "conditions": latest.conditions,
                }
            )
            selected_evidence_changed = False
            if latest and latest.snapshot_id != snapshot.pk:
                old_evidence = snapshot_identity_evidence(
                    latest.snapshot.raw_data if latest.snapshot_id else None,
                    variant_data["external_id"],
                )
                new_evidence = snapshot_identity_evidence(raw, variant_data["external_id"])
                selected_evidence_changed = old_evidence != new_evidence
            if explicit_time or latest_payload != payload or selected_evidence_changed:
                event_key = _hash({"offer": offer.pk, "at": observed_at.isoformat(), **payload})
                PriceRecord.objects.get_or_create(
                    event_key=event_key,
                    defaults={
                        "offer": offer,
                        "snapshot": snapshot,
                        "observed_at": observed_at,
                        **payload,
                    },
                )
            if (
                selected_evidence_changed
                and observed_at >= latest.observed_at
                and current.status == "review"
                and current.product_id is None
                and not current.human_verified
                and not current.reviews.filter(status="deferred").exists()
            ):
                current.status = "unmatched"
                current.save(update_fields=["status"])
            result.append(current)
        if (
            source.adapter in {"technolife", "farnaa", "clothing"}
            and record.get("_variants_complete") is True
            and observed_at >= page.last_seen_at
        ):
            # A complete, successfully validated page can withdraw omitted seller
            # variants. Partial imports and older snapshots must never do so.
            vanished = list(
                RetailerVariant.objects.select_for_update()
                .filter(page=page, is_current=True)
                .exclude(pk__in=[v.pk for v in result])
            )
            for previous in vanished:
                for offer in previous.offers.all():
                    if offer.last_seen_at >= observed_at:
                        raise RecordError(
                            "A same-time or older page cannot withdraw an existing offer"
                        )
                    offer.availability = "discontinued"
                    offer.last_seen_at = observed_at
                    offer.save(update_fields=["availability", "last_seen_at"])
                    payload = _observation_payload(
                        {
                            field: getattr(offer, field)
                            for field in (
                                "price_toman",
                                "availability",
                                "price_kind",
                                "color",
                                "condition",
                                "warranty",
                                "registration",
                                "shipping_toman",
                            )
                        }
                    )
                    event_key = _hash({"offer": offer.pk, "at": observed_at.isoformat(), **payload})
                    PriceRecord.objects.get_or_create(
                        event_key=event_key,
                        defaults={
                            "offer": offer,
                            "snapshot": snapshot,
                            "observed_at": observed_at,
                            **payload,
                        },
                    )
                previous.is_current = False
                previous.save(update_fields=["is_current"])
                ReviewTask.objects.filter(
                    variant=previous, status__in=["pending", "deferred"]
                ).update(status="superseded", resolved_at=observed_at)
        return result


def _retire_legacy_jsonld_variants(source, variant_ids, started):
    """Retire v1 offer IDs only after a fully valid v2 recrawl of their page URL.

    Price evidence and human decisions remain attached to the retired version.
    Unvisited pages, partial runs and variants updated by another import are not
    considered evidence of removal.
    """
    if not variant_ids:
        return []
    with transaction.atomic():
        locked = Source.objects.select_for_update().get(pk=source.pk)
        if getattr(source, "_crawl_lease_token", None):
            assert_crawl_lease(locked, source._crawl_lease_token)
        urls = RetailerVariant.objects.filter(pk__in=variant_ids).values_list("page__url", flat=True)
        legacy = (
            RetailerVariant.objects.filter(
                page__source=source,
                page__url__in=urls,
                is_current=True,
                offers__observations__snapshot__parser_version="jsonld-1",
                offers__seller=source.store,
                offers__last_seen_at__lte=started,
            )
            .exclude(pk__in=variant_ids)
            .exclude(offers__observations__snapshot__parser_version__in=("jsonld-2", "jsonld-3"))
        )
        retired = list(legacy.values_list("pk", flat=True).distinct())
        if retired:
            RetailerVariant.objects.filter(pk__in=retired).update(is_current=False)
            Offer.objects.filter(variant_id__in=retired).update(availability="discontinued")
        return retired


def crawl_source(source, *, dry_run=False):
    """Return an honest success/partial/failed summary; individual records are atomic.

    A failed page or adapter never expires prior offers. The CLI turns failed or
    partial runs into a nonzero exit; Celery raises after persisting failure state.
    """
    if (
        not settings.CATALOG_CAMERA_ENABLED
        and source.config.get("defaults", {}).get("category") == "camera"
    ):
        raise CrawlError("Camera category is retired")
    started = timezone.now()
    window_open = crawl_window_open(started)
    run = (
        None
        if dry_run or not window_open
        else CrawlRun.objects.create(source=source, started_at=started)
    )
    summary = {
        "source": source.key,
        "run_id": run.pk if run else None,
        "dry_run": dry_run,
        "status": "running",
        "discovered": 0,
        "processed": 0,
        "failed": 0,
        "variants": 0,
        "variant_ids": [],
        "new_variant_ids": [],
        "errors": [],
        "coverage": {
            "scope": "unverified",
            "complete_within_configured_scope": False,
            "entire_store_catalog_verified": False,
        },
    }
    if not window_open:
        summary["status"] = "outside_window"
        return summary
    crawler = None
    refresh_coverage = None
    paused = False
    try:
        scoped_source = source
        existing_ids = None
        if settings.CRAWL_EXISTING_ONLY:
            scoped_source, existing_ids, refresh_coverage = existing_refresh_scope(source)
        records = ()
        if existing_ids is None or existing_ids:
            crawler = CrawlerRegistry.get(source.adapter)(scoped_source)
            records = crawler.records()
        else:
            summary["coverage"]["complete_within_configured_scope"] = True
        for record in records:
            if not crawl_window_open():
                paused = True
                break
            summary["discovered"] += 1
            try:
                if existing_ids is not None and str(record.get("external_id")) not in existing_ids:
                    raise RecordError("Existing-only refresh cannot create a new product page")
                variants = ingest_record(source, record, dry_run=dry_run)
                summary["processed"] += 1
                summary["variants"] += len(variants)
                summary["variant_ids"].extend(v.pk for v in variants if v.pk is not None)
                summary["new_variant_ids"].extend(
                    v.pk for v in variants if v.pk is not None and v._ingestion_created
                )
            except CrawlLeaseLost:
                raise
            except Exception as exc:
                logger.exception("Record ingestion failed for %s", source.key)
                summary["failed"] += 1
                summary["errors"].append(
                    {
                        "external_id": str(record.get("external_id", ""))
                        if isinstance(record, dict)
                        else "",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
    except CrawlWindowClosed:
        paused = True
    except Exception as exc:
        logger.exception("Crawl failed for %s", source.key)
        summary["failed"] += 1
        summary["errors"].append({"error": f"{type(exc).__name__}: {exc}"})
    if crawler is not None:
        summary["failed"] += len(crawler.errors)
        summary["errors"].extend(crawler.errors)
        summary["coverage"].update(crawler.coverage)
    if refresh_coverage is not None:
        summary["coverage"].update(refresh_coverage)
    if (
        not paused
        and crawl_window_open()
        and not dry_run
        and not settings.CRAWL_EXISTING_ONLY
        and isinstance(source.config, dict)
        and source.config.get("cache_images") is True
        and not source.store.is_demo
    ):
        try:
            summary["coverage"]["image_cache"] = cache_source_images(source)
        except CrawlWindowClosed:
            paused = True
        except Exception as error:
            logger.exception("Product image caching failed for %s", source.key)
            summary["coverage"]["image_cache"] = {"error": type(error).__name__}
    coverage = summary["coverage"]
    if paused:
        coverage["complete_within_configured_scope"] = False
        coverage["crawl_window_closed"] = True
        if refresh_coverage is not None:
            # Do not skip the unfetched tail of a round-robin batch tomorrow.
            previous = (
                CrawlRun.objects.filter(source=source, coverage__scope="existing_pages_refresh")
                .exclude(status="running")
                .order_by("-pk")
                .first()
            )
            coverage["refresh_cursor"] = (
                previous.coverage.get("refresh_cursor", 0) if previous else 0
            )
    expected_limits = set(coverage.get("scope_limits", []))
    completed_bounded_refresh = (
        coverage.get("bounded_refresh") is True
        and coverage.get("scope") == "configured_catalog_discovery"
        and bool(expected_limits)
        and expected_limits
        <= {
            "max_pages",
            "max_products",
            "combined_max_products",
            "robots_pagination",
            "robots_catalogs",
        }
        and summary["processed"] > 0
        and not summary["failed"]
        and coverage.get("fetched_product_pages") == coverage.get("product_urls")
    )
    if (
        not paused
        and not coverage["complete_within_configured_scope"]
        and not summary["failed"]
        and not completed_bounded_refresh
    ):
        summary["failed"] += 1
        summary["errors"].append(
            {"error": "Configured crawl scope is incomplete", "stage": "coverage"}
        )
    if summary["failed"]:
        summary["coverage"]["complete_within_configured_scope"] = False
    summary["coverage"]["entire_store_catalog_verified"] = False
    # A scheduled bounded refresh may finish normally without exhausting its
    # category. Keep that limitation explicit; only fully covered runs can
    # perform legacy parser retirement beyond the records actually fetched.
    if coverage.get("bounded_refresh"):
        coverage["scheduled_refresh_complete"] = bool(
            not paused
            and not summary["failed"]
            and (coverage["complete_within_configured_scope"] or completed_bounded_refresh)
        )
    if (
        source.adapter == "jsonld"
        and not dry_run
        and not summary["failed"]
        and coverage["complete_within_configured_scope"]
    ):
        try:
            summary["coverage"]["legacy_variant_ids_retired"] = _retire_legacy_jsonld_variants(
                source, summary["variant_ids"], started
            )
        except Exception as exc:
            summary["failed"] += 1
            summary["coverage"]["complete_within_configured_scope"] = False
            summary["errors"].append({"stage": "parser_migration", "error": str(exc)})
    summary["status"] = (
        "paused"
        if paused
        else (
            "partial"
            if summary["failed"] and summary["processed"]
            else "failed"
            if summary["failed"]
            else "success"
        )
    )
    summary["variant_ids"] = list(dict.fromkeys(summary["variant_ids"]))
    summary["new_variant_ids"] = list(dict.fromkeys(summary["new_variant_ids"]))
    if run:
        finished = timezone.now()
        delay_minutes = max(source.interval_minutes, 1)
        if refresh_coverage is not None and summary["status"] == "failed":
            delay_minutes = failed_refresh_delay(source, run.pk)
            coverage["failure_backoff_minutes"] = delay_minutes
        fields = {
            field: summary[field]
            for field in ("status", "discovered", "processed", "failed", "errors", "coverage")
        }
        CrawlRun.objects.filter(pk=run.pk, status="running", finished_at__isnull=True).update(
            **fields, finished_at=finished
        )
        schedule = {
            "last_crawled_at": finished,
            "next_crawl_at": finished
            if paused
            else finished + timedelta(minutes=delay_minutes),
        }
        lease_token = getattr(source, "_crawl_lease_token", None)
        if lease_token:
            Source.objects.filter(
                pk=source.pk, crawl_lease_token=lease_token, crawl_lease_expires_at__gt=finished
            ).update(**schedule)
        else:
            Source.objects.filter(pk=source.pk).update(**schedule)
    return summary
