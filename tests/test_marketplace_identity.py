from copy import deepcopy
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from catalog.models import CatalogProduct, Category, Offer, RetailerVariant, Source, Store
from catalog.services.observed_pricing import observed_price_quotes
from catalog.source_scope import is_source_scoped
from ingestion.digital_evidence import digital_property_claims, digital_text_claims
from ingestion.identity_evidence import PUBLIC_IDENTITY_SCOPE
from ingestion.services import ingest_record
from matching.evidence import evidence_snapshot_for_variant, selected_scope_gaps
from matching.exact_catalog import _source_proof, exact_identity_for
from matching.services import match_variant, merge_products

pytestmark = pytest.mark.django_db


@pytest.fixture
def marketplace():
    Category.objects.create(slug="console", name="Console")
    store = Store.objects.create(slug="tech", name="Marketplace")
    return Source.objects.create(
        store=store,
        adapter="technolife",
        key="tech",
        base_url="https://shop.example",
        config={"allow_structured_identity": False},
    )


def seller(sku, merchant, color="مشکی", code="#1a1a1a"):
    return {
        "external_id": sku,
        "marketplace_seller": merchant,
        "price": 75_000_000,
        "currency": "IRT",
        "price_kind": "cash",
        "availability": "in_stock",
        "color": color,
        "_color_evidence": {
            "status": "observed",
            "value": color,
            "code": code,
            "observations": [
                {
                    "source": "seller_items_component.color",
                    "normalized": color,
                    "code": code,
                    "ambiguous": False,
                }
            ],
        },
    }


def marketplace_record(code="76719", *, complete=False):
    brand = "sony" if complete else "nintendo"
    model = "playstation 5 pro digital edition - usa" if complete else "switch 2 console - black"
    title = (
        "پلی استیشن 5 پرو دیجیتال آمریکا سفید 2 ترابایت"
        if complete
        else "کنسول نینتندو سوییچ 2 مشکی"
    )
    color, color_code = ("سفید", "#ffffff") if complete else ("مشکی", "#1a1a1a")
    attrs = {"edition": "digital", "storage_gb": 2048, "region": "usa"} if complete else {}
    options = [
        seller("a", "merchant-a", color, color_code),
        seller("b", "merchant-b", color, color_code),
    ]
    retailer = {
        "model": model,
        "field_evidence": {
            "model": {
                "status": "observed",
                "value": model,
                "observations": [{"source": "model", "raw": model}],
            }
        },
        "payment_source": "regular seller_items only; cluster_seller_items LOAN/BNPL excluded",
    }
    if complete:
        retailer.update(
            shared_color_entity=True,
            properties=[
                {
                    "label": "نوع درایو بازی",
                    "value": "فاقد درایو نوری",
                    "source": "state.configurations[0].info[1]",
                }
            ],
        )
        for option in options:
            option["_selected_entity"] = {
                "source": "retailer.product",
                "scope": "product_color_options",
                "brand": brand,
                "model": model,
            }
            option["_selected_identity"] = [
                {"field": "region", "value": "usa", "raw": "آمریکا", "source": "spec.region"},
                {
                    "field": "storage_gb",
                    "value": 2048,
                    "raw": "2 ترابایت",
                    "source": "spec.storage",
                },
            ]
    return {
        "external_id": "TLP-" + code,
        "url": "https://shop.example/product-" + code + "/",
        "title": title,
        "category": "console",
        "brand": brand,
        "model": model,
        "attributes": attrs,
        "variants": options,
        "_variants_complete": True,
        "_identity_source_scope": PUBLIC_IDENTITY_SCOPE,
        "_retailer_evidence": retailer,
    }


def test_console_edition_proof_recovers_saved_title_and_explicit_drive(marketplace):
    record = marketplace_record(complete=True)
    a, b = ingest_record(marketplace, record)
    assert exact_identity_for(a).eligible
    linked = evidence_snapshot_for_variant(a)
    assert "edition" not in selected_scope_gaps(a, linked["item"], linked["snapshot"].raw_data)
    assert _source_proof(a)
    match_variant(a)
    a.refresh_from_db()
    b.refresh_from_db()
    assert a.product_id == b.product_id and a.product_id is not None
    assert not is_source_scoped(a.product)


def test_legacy_sellers_share_one_source_scoped_product_and_keep_global_scope_separate(
    marketplace, client
):
    a, b = ingest_record(marketplace, marketplace_record())
    assert not exact_identity_for(a).eligible
    assert CatalogProduct.objects.count() == 0
    stream = StringIO()
    call_command("repair_catalog_matches", stdout=stream)
    assert CatalogProduct.objects.count() == 0
    assert '"console": 2' in stream.getvalue()
    call_command("repair_catalog_matches", "--apply", stdout=StringIO())
    a.refresh_from_db()
    b.refresh_from_db()
    assert a.product_id == b.product_id and a.product_id is not None
    product = a.product
    assert is_source_scoped(product)
    assert len(observed_price_quotes([product])[product.pk]) == 2
    response = client.get(reverse("product", args=[product.pk]))
    assert response.status_code == 200
    assert response.context["visible_seller_count"] == 2
    c, d = ingest_record(marketplace, marketplace_record("76720"))
    match_variant(c)
    c.refresh_from_db()
    d.refresh_from_db()
    assert c.product_id == d.product_id != product.pk
    with pytest.raises(ValidationError):
        merge_products(c.product, product)


def test_conflicting_color_or_unverified_option_is_not_grouped(marketplace):
    record = marketplace_record()
    record["variants"][1] = seller("b", "merchant-b", "سفید", "#ffffff")
    a, b = ingest_record(marketplace, record)
    match_variant(a)
    a.refresh_from_db()
    b.refresh_from_db()
    assert a.product_id is None and b.product_id is None


def fixed_console_bundle(code, *, conditional=False):
    record = marketplace_record(code)
    record["brand"] = "sony"
    record["model"] = "playstation 5 slim with extra controller"
    record["title"] = "پلی استیشن 5 اسلیم به همراه دسته اضافی"
    if conditional:
        record["title"] += " یا پایه شارژر"
    record["_retailer_evidence"]["shared_color_entity"] = True
    proof = record["_retailer_evidence"]["field_evidence"]["model"]
    proof["value"] = record["model"]
    proof["observations"] = [{"source": "model", "raw": record["model"]}]
    for row in record["variants"]:
        row["_selected_entity"] = {
            "source": "retailer.product",
            "scope": "product_color_options",
            "brand": "sony",
            "model": record["model"],
        }
    return record


def test_verified_fixed_console_bundle_groups_only_the_same_selected_page(marketplace):
    a, b = ingest_record(marketplace, fixed_console_bundle("90001"))
    match_variant(a)
    a.refresh_from_db()
    b.refresh_from_db()
    assert a.product_id and a.product_id == b.product_id
    assert a.product.attributes["source_scope"]["bundle_fingerprint"]
    c, d = ingest_record(marketplace, fixed_console_bundle("90002"))
    match_variant(c)
    c.refresh_from_db()
    d.refresh_from_db()
    assert c.product_id == d.product_id and c.product_id != a.product_id


def test_conditional_console_bundle_remains_unmatched(marketplace):
    a, b = ingest_record(marketplace, fixed_console_bundle("90003", conditional=True))
    match_variant(a)
    a.refresh_from_db()
    b.refresh_from_db()
    assert a.product_id is None and b.product_id is None
    assert not CatalogProduct.objects.exists()


def test_source_scoped_product_loses_membership_when_selected_option_changes(marketplace):
    record = marketplace_record()
    started = timezone.now() - timedelta(minutes=3)
    a, b = ingest_record(marketplace, record, observed_at=started)
    match_variant(a)
    a.refresh_from_db()
    assert a.product_id
    old_product = a.product
    changed = deepcopy(record)
    changed["variants"] = [
        seller("a", "merchant-a", "سفید", "#ffffff"),
        seller("b", "merchant-b", "سفید", "#ffffff"),
    ]
    new = ingest_record(marketplace, changed, observed_at=started + timedelta(minutes=1))
    a.refresh_from_db()
    assert not a.is_current
    assert all(row.product_id is None for row in new)
    assert not observed_price_quotes([old_product])[old_product.pk]
    assert RetailerVariant.objects.filter(page=a.page, is_current=True).count() == 2
    assert Offer.objects.filter(variant__in=new).count() == 2


def test_edition_extraction_and_tab_icon(client):
    assert (
        digital_property_claims("console", {"نوع درایو بازی": "فاقد درایو نوری"}, "spec")[0][
            "value"
        ]
        == "digital"
    )
    values = {
        claim["value"]
        for claim in digital_text_claims("console", "PS5 Digital Edition with disc drive", "title")
        if claim["field"] == "edition"
    }
    assert values == {"digital", "disc"}
    assert not digital_text_claims("console", "Nintendo Switch 2", "title")
    assert any(
        c["field"] == "storage_gb" and c["value"] == 512
        for c in digital_text_claims("console", "Xbox Series S Robot White 512GB", "title")
    )
    assert not any(
        c["field"] == "storage_gb"
        for c in digital_text_claims("console", "PS5 825GB / 1TB", "title")
    )
    assert b"favicon.svg" in client.get(reverse("home")).content


def test_same_marketplace_page_does_not_merge_different_known_capacities(marketplace):
    record = marketplace_record()
    record["_retailer_evidence"]["shared_color_entity"] = True
    for option, storage in zip(record["variants"], (256, 512), strict=True):
        option["_selected_entity"] = {
            "source": "retailer.product",
            "scope": "product_color_options",
            "brand": record["brand"],
            "model": record["model"],
        }
        option["_selected_identity"] = [
            {
                "field": "storage_gb",
                "raw": f"{storage} GB",
                "value": storage,
                "source": "selected.spec",
            }
        ]
    a, b = ingest_record(marketplace, record)
    match_variant(a)
    a.refresh_from_db()
    b.refresh_from_db()
    assert a.product_id is None and b.product_id is None
    assert not CatalogProduct.objects.exists()


def test_selected_properties_recover_evidence_across_categories_without_parent_guess():
    variant = SimpleNamespace(
        category=SimpleNamespace(slug="audio"),
        brand="example",
        model="studio 701",
        title="Studio 701",
        attributes={"connection": "bluetooth", "anc": True},
    )
    item = {
        "title": variant.title,
        "_selected_entity": {
            "source": "selected.product",
            "brand": variant.brand,
            "model": variant.model,
        },
        "_selected_properties": [
            {"label": "نوع اتصال", "value": "بلوتوث", "source": "selected.spec"},
            {"label": "حذف نویز فعال", "value": "دارد", "source": "selected.spec"},
        ],
    }
    assert selected_scope_gaps(variant, item, {"title": variant.title}) == []
    properties = item.pop("_selected_properties")
    record = {
        "title": variant.title,
        "variants": [item, {}],
        "_retailer_evidence": {"properties": properties},
    }
    assert set(selected_scope_gaps(variant, item, record)) == {"connection", "anc"}


@pytest.mark.parametrize(
    "category", ["audio", "laptop", "monitor", "phone", "tablet", "television", "watch"]
)
def test_verified_marketplace_seller_scope_is_not_console_specific(marketplace, category):
    Category.objects.create(slug=category, name=category)
    record = marketplace_record()
    record.update(category=category, brand="example", model="sample model", title="Sample model")
    record["_retailer_evidence"]["model"] = record["model"]
    record["_retailer_evidence"]["field_evidence"]["model"].update(
        value=record["model"], observations=[{"source": "model", "raw": record["model"]}]
    )
    a, b = ingest_record(marketplace, record)
    match_variant(a)
    a.refresh_from_db()
    b.refresh_from_db()
    assert a.product_id == b.product_id and a.product_id is not None
    assert is_source_scoped(a.product)


def test_missing_iphone_registry_is_not_guessed_from_marketplace_page(marketplace):
    Category.objects.create(slug="phone", name="Phone")
    record = marketplace_record()
    record.update(category="phone", brand="apple", model="iphone 17 pro", title="iPhone 17 Pro")
    record["_retailer_evidence"]["model"] = record["model"]
    record["_retailer_evidence"]["field_evidence"]["model"].update(
        value=record["model"], observations=[{"source": "model", "raw": record["model"]}]
    )
    a, b = ingest_record(marketplace, record)
    match_variant(a)
    a.refresh_from_db()
    b.refresh_from_db()
    assert a.product_id is None and b.product_id is None
