"""Synthetic retailer state contracts and exact cross-store identity integration.

Fixtures can explicitly declare package/condition to exercise complete identities;
those declarations are test inputs, not claims about the current retailer pages.
"""

import gzip
import json
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from catalog.models import CatalogProduct, Category, Offer, Source, Store
from catalog.profiles import missing_identity
from catalog.services.pricing import price_summary
from ingestion.http import CrawlError, bounded_gzip
from ingestion.retailers import FarnaaCrawler, TechnolifeCrawler, technical_attributes
from ingestion.services import ingest_record
from matching.services import match_variant


def page(
    adapter, *, capacity=256, ram=8, available=True, package=None, condition=None, registration=None
):
    properties = {"حافظه داخلی": f"{capacity} گیگابایت", "حافظه RAM": f"{ram} گیگابایت"}
    if package is not None:
        properties["package"] = package
    if registration is not None:
        properties["نوع سیم کارت"] = "dual sim"
    title = f"Samsung Galaxy A56 5G {capacity}GB"
    if adapter == "technolife":
        data = {
            "product_info": {
                "code": "TLP-99485",
                "title": title,
                "model": f"Samsung Galaxy A56 5G {capacity}/{ram}GB - Vietnam",
                "brand": {"enName": "Samsung"},
                "category": {"name": "گوشی موبایل"},
                "sub_images": [{"image": "https://www.technolife.com/image/a56.png"}],
            },
            "configurations_component": [
                {"info": [{"item": k, "value": v} for k, v in properties.items()]}
            ],
            "seller_items_component": [
                {
                    "color": {"value": "black"},
                    "seller_items": [
                        {
                            "_id": "seller-a",
                            "price": 107000000,
                            "discounted_price": 106663000,
                            "available": 5 if available else 0,
                            "guarantee": "18 months",
                            **({"registration": registration} if registration is not None else {}),
                        }
                    ],
                }
            ],
        }
        state = {
            "props": {"pageProps": {"dehydratedState": {"queries": [{"state": {"data": data}}]}}}
        }
        markup = (
            '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(state) + "</script>"
        )
        if condition is not None:
            schema = {
                "@type": "Product",
                "sku": "99485",
                "name": title,
                "offers": {
                    "@type": "Offer",
                    "identifier": "seller-a",
                    "itemCondition": condition,
                    "price": 106663000,
                },
            }
            markup += '<script type="application/ld+json">' + json.dumps(schema) + "</script>"
        return markup
    schema = {
        "type": "Product",
        "name": title,
        "brand": {"name": "سامسونگ"},
        "image": "https://media.farnaa.com/media/a56.webp",
        "additionalProperty": [{"name": k, "value": v} for k, v in properties.items()],
        # This misleading currency tag must not scale the explicit UI price.
        "offers": {"price": 105999000, "priceCurrency": "IRR"},
    }
    if condition is not None:
        schema["offers"]["itemCondition"] = condition
    offers = [
        {
            "VariantId": 91350,
            "SellerPrice": 105999000,
            "Count": 3 if available else 0,
            "ProductOption": "gray",
            "Guarantee": "18 months",
            **({"registration": registration} if registration is not None else {}),
        }
    ]
    return (
        '<script type="application/ld+json">' + json.dumps(schema) + "</script>"
        f'<span class="category"><p>samsung galaxy a56 5g {capacity}gb and {ram}gb ram mobile phone</p></span>'
        "<script>var variants = " + json.dumps(offers) + "; doNotExecute();</script>"
    )


def parsed(adapter, **kwargs):
    origin = "https://www.technolife.com" if adapter == "technolife" else "https://farnaa.com"
    source = SimpleNamespace(adapter=adapter, base_url=origin, config={})
    cls = TechnolifeCrawler if adapter == "technolife" else FarnaaCrawler
    path = "/product-99485/long-title" if adapter == "technolife" else "/product/43540/mobile/a56"
    return next(
        cls(source).parse_html(page(adapter, **kwargs), origin + path, {"category": "phone"})
    )


def technolife_spec_record(
    category,
    title,
    model,
    groups,
    *,
    mpn="99485",
    samples=None,
    seller_groups=None,
    option_title="رنگ",
):
    soup = BeautifulSoup(
        page("technolife", condition="https://schema.org/NewCondition"), "html.parser"
    )
    script = soup.select_one("#__NEXT_DATA__")
    state = json.loads(script.string)
    data = state["props"]["pageProps"]["dehydratedState"]["queries"][0]["state"]["data"]
    data["product_info"].update(title=title, model=model, sample_configurations=samples or [])
    data["configurations_component"] = [
        {"title": heading, "info": [{"item": label, "value": value} for label, value in rows]}
        for heading, rows in groups
    ]
    if seller_groups is not None:
        data["product_info"].update(
            show_color=True, image_group_attribute_type={"display_title": option_title}
        )
        data["seller_items_component"] = seller_groups
    script.string = json.dumps(state)
    schema_script = soup.select_one('script[type="application/ld+json"]')
    schema = json.loads(schema_script.string)
    schema.update(name=title, mpn=mpn)
    schema_script.string = json.dumps(schema)
    crawler = TechnolifeCrawler(SimpleNamespace(adapter="technolife", config={}))
    return next(
        crawler.parse_html(
            str(soup), "https://www.technolife.com/product-99485/", {"category": category}
        )
    )


def test_technolife_component_sections_keep_cpu_and_gpu_separate():
    record = technolife_spec_record(
        "laptop",
        "لپ تاپ مدل Vivobook X1504VA Core 7 150U 16GB 1TB",
        "Vivobook X1504VA",
        [
            ("پردازنده مرکزی", [("سری پردازنده مرکزی", "Core 7"), ("مدل پردازنده مرکزی", "۱۵۰U")]),
            (
                "پردازنده گرافیکی",
                [
                    ("مدل پردازنده", "Intel Graphics"),
                    ("نوع پردازنده گرافیکی", "پردازنده گرافیکی یکپارچه"),
                    ("حافظه اختصاصی پردازنده گرافیکی", "UP TO 4GB"),
                ],
            ),
            (
                "حافظه داخلی",
                [
                    ("نوع حافظه ذخیره سازی", "SSD"),
                    ("ظرفیت حافظه SSD", "1 ترابایت"),
                    ("ظرفیت حافظه HDD", "ندارد"),
                    ("ظرفیت حافظه داخلی", "1 ترابایت"),
                    ("مشخصات حافظه داخلی", "PCIe NVMe"),
                ],
            ),
        ],
        samples=["ظرفیت حافظه RAM: 16 گیگابایت"],
    )
    attrs = record["attributes"]
    assert attrs["cpu"] == "core 7 150u"
    assert attrs["gpu"] == "intel graphics"
    assert attrs["ram_gb"] == 16
    assert "cpu" not in attrs.get("identity_conflicts", [])
    facts = record["variants"][0]["_selected_identity"]
    assert {fact["value"] for fact in facts if fact["field"] == "disk_type"} == {"ssd"}
    assert {fact["value"] for fact in facts if fact["field"] == "gpu_memory_type"} == {"shared"}
    assert not any(fact["field"] == "vram_gb" for fact in facts)


@pytest.mark.parametrize("mpn,expected", [("99485", set()), ("actual-mpn-123", {"actual-mpn-123"})])
def test_technolife_screen_shape_and_merchant_code_do_not_certify_identity(mpn, expected):
    record = technolife_spec_record(
        "television",
        "تلویزیون مدل 55DM4500 سایز 55 اینچ",
        "",
        [
            (
                "مشخصات صفحه نمایش",
                [("نوع صفحه نمایش", "تخت"), ("نوع پنل", "VA"), ("سایز صفحه نمایش", "55 اینچ")],
            )
        ],
        mpn=mpn,
    )
    item = record["variants"][0]
    assert item["_selected_entity"]["model"] == "55dm4500"
    assert item["_selected_entity"]["source"] == "retailer.product_title"
    assert {fact["value"] for fact in item["_selected_identity"] if fact["field"] == "panel"} == {
        "va"
    }
    assert {
        fact.get("value", fact.get("raw"))
        for fact in item["_selected_identity"]
        if fact["field"] == "part_number"
    } == expected


@pytest.mark.parametrize(
    "raw,expected",
    [("دارد+دارد", {True}), ("ندارد", {False}), ("دارد+ندارد", {True, False}), ("نامشخص", set())],
)
def test_technolife_anc_requires_an_explicit_fact(raw, expected):
    record = technolife_spec_record(
        "audio",
        "هندزفری بلوتوثی مدل Redmi Buds 6 Lite",
        "Redmi Buds 6 Lite",
        [("مشخصات فنی", [("قابلیت حذف نویز (ANC)", raw), ("نوع رابط", "بلوتوث")])],
    )
    assert {
        fact["value"]
        for fact in record["variants"][0]["_selected_identity"]
        if fact["field"] == "anc"
    } == expected


@pytest.mark.django_db
@pytest.mark.parametrize(
    "option_title,override,confirmed",
    [("رنگ", {}, True), ("ظرفیت", {}, False), ("رنگ", {"model": "Different model"}, False)],
)
def test_technolife_multiple_sellers_certify_only_explicit_color_scope(
    option_title, override, confirmed
):
    from matching.exact_catalog import _source_proof, exact_identity_for

    Category.objects.create(slug="audio", name="Audio")
    store = Store.objects.create(slug="technolife", name="Technolife")
    source = Source.objects.create(
        key="technolife-audio",
        store=store,
        adapter="technolife",
        base_url="https://www.technolife.com",
        config={"allow_structured_identity": False},
    )
    groups = [
        {
            "color": {"value": "مشکی", "code": "#1a1a1a"},
            "seller_items": [{"_id": "seller-a", "price": 1000000, "available": 1}],
            "cluster_seller_items": [],
        },
        {
            "color": {"value": "سفید", "code": "#ffffff"},
            "seller_items": [{"_id": "seller-b", "price": 1100000, "available": 1, **override}],
            "cluster_seller_items": [],
        },
    ]
    record = technolife_spec_record(
        "audio",
        "هندزفری بلوتوثی مدل Redmi Buds 6 Lite",
        "Redmi Buds 6 Lite",
        [("مشخصات فنی", [("قابلیت حذف نویز (ANC)", "دارد"), ("نوع رابط", "بلوتوث")])],
        mpn="manufacturer-real-123",
        seller_groups=groups,
        option_title=option_title,
    )
    results = ingest_record(source, record)
    assert all(exact_identity_for(v).eligible for v in results)
    assert all(bool(_source_proof(v)) == confirmed for v in results)
    assert all("part_number" not in v.attributes for v in results)
    assert {v.offers.get().color for v in results} == {"مشکی", "سفید"}


@pytest.mark.parametrize(
    "retailer_model, title_model, conflict",
    [
        ("iPhone 17 Pro ZAA Active Registered", "iPhone 17 Pro ZA/A", False),
        ("iPhone 17 Pro Not Active Part Number ZAA", "iPhone 17 Pro ZAA", False),
        ("iPhone 17 Pro ZA/A - Not Active", "iPhone 17 Pro ZA/A", False),
        ("iPhone 17 Pro ZA/A", "iPhone 17 Pro Max ZA/A", True),
        ("iPhone 17 Pro ZA/A", "iPhone 17 Pro CH/A", True),
    ],
)
def test_iphone_retailer_model_keeps_region_and_edition(retailer_model, title_model, conflict):
    source = SimpleNamespace(adapter="technolife", base_url="https://www.technolife.com", config={})
    record = TechnolifeCrawler(source).record(
        url="https://www.technolife.com/product-1/",
        external_id="product-1",
        title=f"گوشی اپل {title_model} ظرفیت 256 گیگابایت رم 12 گیگابایت",
        brand="Apple",
        model=retailer_model,
        category="phone",
        properties=[],
        image="",
        variants=[{"external_id": "offer-1"}],
        evidence={"model": retailer_model},
    )
    assert record["model"] == "iphone 17 pro zaa"
    assert ("model" in record["attributes"].get("identity_conflicts", [])) is conflict
    assert ("_selected_entity" in record["variants"][0]) is not conflict


@pytest.mark.parametrize(
    "markup,expected,selection",
    [
        (
            '<img loading="eager" width="463" height="463" src="/image/watch.png">',
            "watch.png",
            "displayed_product_hero",
        ),
        ('<meta property="og:image" content="/image/watch.png">', "watch.png", "product_og_image"),
        (
            '<img loading="eager" width="600" height="600" src="/image/banner.png">'
            '<img loading="eager" width="70" height="70" src="/image/strap.png">'
            '<meta property="og:image" content="/image/logo.png">',
            "watch.png",
            "product_state",
        ),
        ("", "watch.png", "product_state"),
    ],
)
def test_technolife_uses_product_hero_instead_of_strap_thumbnail(markup, expected, selection):
    info = {
        "main_image": None,
        "sub_images": [{"image": "/image/strap.png"}],
        "color_items": [{"image": {"image": "/image/watch.png"}}],
    }
    result = TechnolifeCrawler.product_image(
        BeautifulSoup(markup, "html.parser"), info, "https://www.technolife.com/product-1/"
    )
    assert result == ("https://www.technolife.com/image/" + expected, selection)


def test_technolife_gallery_fallback_skips_videos_and_handles_missing_images():
    soup = BeautifulSoup("", "html.parser")
    info = {
        "sub_images": [
            {"image": "/image/video.jpg", "video_src": "/video.mp4"},
            {"image": "/image/product.png"},
        ]
    }
    assert TechnolifeCrawler.product_image(soup, info, "https://www.technolife.com")[0] == (
        "https://www.technolife.com/image/product.png"
    )
    assert TechnolifeCrawler.product_image(soup, {}, "https://www.technolife.com")[0] == ""


@pytest.mark.parametrize("adapter,amount", [("technolife", 106663000), ("farnaa", 105999000)])
def test_synthetic_state_shape_extracts_specs_photos_and_toman(adapter, amount):
    record = parsed(adapter)
    assert record["model"] == "galaxy a56 5g"
    assert record["brand"] == "samsung"
    assert record["attributes"]["storage_gb"] == 256
    assert record["attributes"]["ram_gb"] == 8
    assert record["attributes"]["network"] == "5g"
    assert record["image_url"].startswith("https://")
    assert record["variants"][0]["price"] == amount
    assert record["variants"][0]["currency"] == "IRT"
    assert record["variants"][0]["registration"] is None
    assert record["variants"][0]["condition"] is None
    assert "package" not in record["attributes"]
    assert parsed(adapter, available=False)["variants"][0]["availability"] == "out_of_stock"


@pytest.mark.django_db
def test_explicit_synthetic_cross_store_match_capacity_split_images_and_registration():
    Category.objects.create(slug="phone", name="موبایل")
    variants = []
    for adapter, capacity, registration in [
        ("technolife", 256, "registered"),
        ("farnaa", 256, "registered"),
        ("farnaa", 128, "registered"),
        ("farnaa", 256, "unregistered"),
    ]:
        store, _ = Store.objects.get_or_create(
            slug=adapter, defaults={"name": adapter, "is_demo": False}
        )
        source, _ = Source.objects.get_or_create(
            key=adapter,
            defaults={
                "store": store,
                "adapter": adapter,
                "base_url": "https://www.technolife.com"
                if adapter == "technolife"
                else "https://farnaa.com",
                "config": {"allow_structured_identity": True},
            },
        )
        record = parsed(
            adapter,
            capacity=capacity,
            package="standard",
            condition="https://schema.org/NewCondition",
            registration=registration,
        )
        record["external_id"] += f"{capacity}-{registration}"
        variant = ingest_record(source, record)[0]
        decision = match_variant(variant, use_llm=False)
        assert decision.method == "catalog"
        variant.refresh_from_db()
        variants.append(variant)
    assert variants[0].product_id == variants[1].product_id
    assert variants[2].product_id != variants[0].product_id
    assert variants[3].product_id == variants[0].product_id
    assert CatalogProduct.objects.count() == 2
    product = variants[0].product
    assert product.image_url and not product.is_demo
    assert "source_identity" not in product.attributes
    assert "registration" not in product.attributes
    assert price_summary(product)["store_count"] == 1
    summary = price_summary(product, registration="any")
    # Farnaa's observed amount has no verified payment mode; identity matching
    # cannot promote it to a comparable cash price.
    assert summary["store_count"] == 1 and summary["min_price"] == 106663000
    assert Offer.objects.filter(registration="registered").count() == 3
    assert Offer.objects.filter(registration="unregistered").count() == 1
    assert Offer.objects.filter(price_kind="unknown", price_toman=105999000).count() == 3


@pytest.mark.django_db
@pytest.mark.parametrize("adapter", ["technolife", "farnaa"])
def test_missing_package_stays_unknown_without_blocking_trusted_identity(adapter):
    from catalog.models import MatchDecision

    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug=adapter, name=adapter)
    source = Source.objects.create(
        key=adapter,
        store=store,
        adapter=adapter,
        base_url="https://" + ("www.technolife.com" if adapter == "technolife" else "farnaa.com"),
        config={"allow_structured_identity": True},
    )
    record = parsed(adapter, condition="https://schema.org/NewCondition", registration="registered")
    assert "package" not in record["attributes"]
    assert record["_retailer_evidence"]["field_evidence"]["package"]["status"] == "missing"
    variant = ingest_record(source, record)[0]
    decision = match_variant(variant, use_llm=False)
    assert isinstance(decision, MatchDecision)
    assert decision.evidence["package_basis"] == "ordinary"
    assert "package" not in decision.evidence["missing"]
    variant.refresh_from_db()
    assert variant.product_id == decision.product_id
    assert "package" not in variant.attributes
    assert "package" not in decision.product.attributes


@pytest.mark.django_db
def test_source_registration_default_cannot_certify_selected_phone():
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="technolife", name="Technolife")
    source = Source.objects.create(
        key="technolife",
        store=store,
        adapter="technolife",
        base_url="https://www.technolife.com",
        config={"allow_structured_identity": True, "defaults": {"registration": "registered"}},
    )
    record = parsed("technolife", package="standard")
    # Legacy adapter output may repeat a configured policy even when there is
    # no selected seller claim. The new public observation cannot certify it.
    record["variants"][0]["registration"] = "registered"
    variant = ingest_record(source, record)[0]
    assert "registration" not in variant.attributes
    assert variant.offers.get().registration == "unknown"
    decision = match_variant(variant, use_llm=False)
    assert decision.reason == "exact_identity_incomplete"
    assert "registration" not in decision.evidence["missing"]
    assert "sim_configuration" in decision.evidence["missing"]
    assert "registration" not in decision.evidence.get("deterministic_recovery", {}).get(
        "fields", {}
    )


@pytest.mark.django_db
@pytest.mark.parametrize("adapter", ["technolife", "farnaa"])
def test_missing_condition_stays_unknown_in_evidence_and_defaults_to_new_publicly(adapter):
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug=adapter, name=adapter)
    source = Source.objects.create(
        key=adapter,
        store=store,
        adapter=adapter,
        base_url="https://" + ("www.technolife.com" if adapter == "technolife" else "farnaa.com"),
        config={"allow_structured_identity": True},
    )
    record = parsed(adapter, package="standard", registration="registered")
    assert record["variants"][0]["condition"] is None
    assert record["variants"][0]["_condition_evidence"] == {"status": "missing", "observations": []}
    variant = ingest_record(source, record)[0]
    match_variant(variant, use_llm=False)
    variant.refresh_from_db()
    assert variant.product_id is not None
    offer = variant.offers.get()
    assert offer.condition == "unknown"
    assert offer.public_condition == "new"
    expected = offer.price_toman if offer.price_kind == "cash" else None
    assert price_summary(variant.product, registration="any")["min_price"] == expected


@pytest.mark.django_db
def test_farnaa_unverified_payment_mode_preserves_quote_but_excludes_cash_comparison():
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="farnaa", name="Farnaa")
    source = Source.objects.create(
        key="farnaa",
        store=store,
        adapter="farnaa",
        base_url="https://farnaa.com",
        config={"allow_structured_identity": True},
    )
    record = parsed(
        "farnaa",
        package="standard",
        condition="https://schema.org/NewCondition",
        registration="registered",
    )
    assert record["variants"][0]["price_kind"] == "unknown"
    assert record["variants"][0]["price"] == 105999000
    variant = ingest_record(source, record)[0]
    match_variant(variant, use_llm=False)
    variant.refresh_from_db()
    offer = variant.offers.get()
    assert offer.condition == "new" and offer.availability == "in_stock"
    assert offer.price_kind == "unknown" and offer.price_toman == 105999000
    assert price_summary(variant.product, registration="any")["min_price"] is None
    assert offer.observations.get().snapshot.raw_data["variants"][0]["price"] == 105999000


@pytest.mark.django_db
@pytest.mark.parametrize("enabled,package", [(False, "standard"), (True, "bundle-test")])
def test_structured_catalog_requires_explicit_opt_in_and_unambiguous_package(enabled, package):
    Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(slug="farnaa", name="فرنا")
    source = Source.objects.create(
        key="farnaa",
        store=store,
        adapter="farnaa",
        base_url="https://farnaa.com",
        config={"allow_structured_identity": enabled},
    )
    record = parsed("farnaa")
    record["attributes"]["package"] = package
    variant = ingest_record(source, record)[0]
    match_variant(variant, use_llm=False)
    variant.refresh_from_db()
    assert variant.product_id is None
    assert variant.reviews.filter(status="pending").exists()


def test_unknown_numeric_specs_and_unspecified_bundle_composition_are_not_guessed():
    evidence = {}
    attrs = technical_attributes(
        "phone", {"حافظه داخلی": "نامشخص"}, "Galaxy A56 bundle", "", evidence=evidence
    )
    assert "storage_gb" not in attrs and "package" not in attrs
    assert evidence["package"]["status"] == "ambiguous"
    claim = evidence["package"]["observations"]
    assert len(claim) == 1
    assert claim[0]["source"] == "title/model"
    assert claim[0]["raw"].strip() == "galaxy a56 bundle"


def test_retailer_specs_recognize_explicit_network_gpu_and_sim_labels():
    phone = technical_attributes("phone", {"شبکه اینترنت": "5G", "شبکه Wi-Fi": "6e"}, "", "")
    assert phone["network"] == "5g"
    assert "network" not in technical_attributes("phone", {"شبکه Wi-Fi": "5GHz"}, "", "")
    assert (
        technical_attributes("laptop", {"مدل کارت گرافیک": "GeForce MX330"}, "", "")["gpu"]
        == "geforce mx330"
    )
    assert (
        technical_attributes(
            "tablet", {"قابلیت پشتیبانی از سیم کارت": "دارد - یک سیم کارت"}, "", ""
        )["connectivity"]
        == "cellular"
    )
    assert (
        technical_attributes("tablet", {"پشتیبانی از سیم‌ کارت": "ندارد"}, "", "")["connectivity"]
        == "wifi"
    )
    assert "connectivity" not in technical_attributes("tablet", {"شبکه Wi-Fi": "دارد"}, "", "")
    assert technical_attributes("watch", {}, "", "ساعت ۴۶ میلی‌متری")["case_mm"] == 46


def test_retailer_phone_uses_corroborated_title_and_refuses_conflicting_storage():
    crawler = TechnolifeCrawler(SimpleNamespace(adapter="technolife", config={}))
    values = dict(
        url="https://www.technolife.com/product-1/",
        external_id="1",
        title="گوشی موبایل شیائومی Redmi 15C 4G دو سیم کارت ظرفیت 256 گیگابایت رم 8 گیگابایت",
        brand="Xiaomi",
        model="",
        category="phone",
        properties={},
        image="",
        variants=[],
        evidence={},
    )
    record = crawler.record(**values)
    assert record["model"] == "redmi 15c 4g"
    assert record["attributes"]["storage_gb"] == 256
    assert record["attributes"]["ram_gb"] == 8
    assert record["attributes"]["network"] == "4g"
    values["properties"] = {"حافظه داخلی": "128 گیگابایت"}
    conflicted = crawler.record(**values)
    assert "storage_gb" not in conflicted["attributes"]
    assert conflicted["attributes"]["identity_conflicts"] == ["storage_gb"]


def test_retailer_retains_listing_with_conflicting_bilingual_title():
    crawler = FarnaaCrawler(SimpleNamespace(adapter="farnaa", config={}))
    title = (
        "گوشی موبایل مدل Galaxy A17 5G ظرفیت 256 گیگابایت و رم 8 گیگابایت "
        "Samsung Galaxy A17 4G 128GB Storage 8GB RAM Mobile Phone"
    )
    record = crawler.record(
        url="https://farnaa.com/product/1/mobile/galaxy-a17/",
        external_id="1",
        title=title,
        brand="Samsung",
        model="Galaxy A17 4G",
        category="phone",
        properties={"حافظه داخلی": "256 گیگابایت", "شبکه اینترنت": "5G"},
        image="",
        variants=[],
        evidence={},
    )
    assert record["title"] == title
    attrs = record["attributes"]
    assert attrs["ram_gb"] == 8
    assert "storage_gb" not in attrs
    assert "network" not in attrs
    assert {"storage_gb", "network"} <= set(attrs["identity_conflicts"])
    assert "source_identity_conflict" in missing_identity(
        "phone", record["brand"], record["model"], attrs
    )
    fields = record["_retailer_evidence"]["field_evidence"]
    assert fields["storage_gb"]["status"] == fields["network"]["status"] == "conflict"
    assert any(row["raw"] == title for row in fields["storage_gb"]["observations"])


def test_cellular_conflict_is_quarantined_and_decimal_network_is_not_5g():
    attrs = technical_attributes("phone", {"شبکه اینترنت": "4.5G"}, "Galaxy A16 4G", "")
    assert attrs["network"] == "4g"
    attrs = technical_attributes(
        "tablet",
        {"قابلیت پشتیبانی از سیم کارت": "ندارد", "شبکه های ارتباطی": "LTE"},
        "Tab A Wi-Fi",
        "",
    )
    assert "connectivity" not in attrs
    assert attrs["identity_conflicts"] == ["connectivity"]


@pytest.mark.parametrize(("title_network", "spec_network"), [("5G", "4G"), ("4G", "5G")])
def test_phone_network_conflict_is_quarantined_in_both_directions(title_network, spec_network):
    crawler = TechnolifeCrawler(SimpleNamespace(config={}, adapter="technolife"))
    record = crawler.record(
        url="https://www.technolife.com/product-1/",
        external_id="one",
        title=f"گوشی موبایل مدل Galaxy A17 {title_network} ظرفیت 128 گیگابایت و رم 8 گیگابایت",
        brand="Samsung",
        model=f"Galaxy A17 {title_network}",
        category="phone",
        properties={"شبکه اینترنت": spec_network},
        image="",
        variants=[],
        evidence={},
    )
    assert "network" not in record["attributes"]
    assert record["attributes"]["identity_conflicts"] == ["network"]
    assert "source_identity_conflict" in missing_identity(
        "phone", record["brand"], record["model"], record["attributes"]
    )


@pytest.mark.parametrize(
    ("model", "network_spec", "expected"),
    [("Alpha", "2G/3G/4G", "4g"), ("Alpha 5G", "", "5g"), ("Alpha 4G", "4.5G", "4g")],
)
def test_phone_network_requires_no_conflict_when_evidence_is_missing_or_equivalent(
    model,
    network_spec,
    expected,
):
    attrs = technical_attributes("phone", {"شبکه اینترنت": network_spec}, model, "")
    assert attrs["network"] == expected
    assert "identity_conflicts" not in attrs


@pytest.mark.django_db
@pytest.mark.parametrize("previously_known", [True, False])
def test_new_conflicting_source_specs_withdraw_old_price_without_rewriting_history(
    previously_known,
):
    from django.utils import timezone

    from catalog.models import ReviewTask

    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="conflict", name="Store", is_demo=False)
    source = Source.objects.create(
        key="conflict",
        store=store,
        adapter="technolife",
        base_url="https://www.technolife.com",
        config={"allow_structured_identity": True},
    )
    record = parsed("technolife", package="standard", condition="https://schema.org/NewCondition")
    # Exercise a canonical created under the old identity contract; an older
    # unobserved network could legitimately have been linked before exact-v2.
    record.pop("_identity_source_scope", None)
    for item in record["variants"]:
        item.pop("_selected_identity", None)
    if not previously_known:
        record["attributes"].pop("network")
    variant = ingest_record(source, record, observed_at=timezone.now() - timedelta(hours=1))[0]
    from matching.services import create_product_from_variant

    create_product_from_variant(variant)
    variant.refresh_from_db()
    product = variant.product
    observation = variant.offers.get().observations.first()
    record["attributes"].pop("network", None)
    record["attributes"]["identity_conflicts"] = ["network"]
    replacement = ingest_record(source, record)[0]
    assert isinstance(match_variant(replacement, use_llm=False), ReviewTask)
    variant.refresh_from_db()
    assert not variant.is_current
    assert price_summary(product, registration="any")["min_price"] is None
    observation.refresh_from_db()
    assert observation.price_toman == 106663000
    assert replacement.pk != variant.pk


def test_numeric_units_do_not_turn_megabytes_or_millimeters_into_gigabytes_or_inches():
    attrs = technical_attributes(
        "watch",
        {
            "حافظه داخلی": "16 مگابایت",
            "حافظه RAM": "256 مگابایت",
            "اندازه صفحه نمایش": "46 میلی متر",
        },
        "",
        "",
    )
    assert attrs["storage_gb"] == 16 / 1024
    assert attrs["ram_gb"] == 256 / 1024
    assert "screen_inches" not in attrs
    assert "ram_gb" not in technical_attributes("phone", {"حافظه RAM": "8 واحد نامعلوم"}, "", "")


def test_farnaa_dom_specs_are_used_when_schema_has_no_additional_properties():
    html = page("farnaa")
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    node = soup.select_one('script[type="application/ld+json"]')
    data = json.loads(node.string)
    properties = data.pop("additionalProperty")
    node.string = json.dumps(data)
    dom = "".join(
        f'<li class="specification-item"><p class="specification-label">{p["name"]}</p><div class="specification-value">{p["value"]}</div></li>'
        for p in properties
    )
    source = SimpleNamespace(adapter="farnaa", config={})
    record = next(
        FarnaaCrawler(source).parse_html(
            str(soup) + dom, "https://farnaa.com/product/43540/mobile/a56", {"category": "phone"}
        )
    )
    assert record["attributes"]["storage_gb"] == 256
    assert record["variants"][0]["price"] == 105999000


@pytest.mark.parametrize(
    ("schema_label", "dom_label"),
    [
        ("پردازنده گرافیکی", "پردازنده   گرافیکی"),
        ("پردازنده گرافیکی", "پردازنده‌ گرافیکی"),
        ("پردازنده گرافیکی - GPU", " پردازنده گرافیکی - gpu "),
    ],
)
def test_farnaa_dom_schema_conflicts_preserve_both_claims_and_quarantine_identity(
    schema_label, dom_label
):
    soup = BeautifulSoup(page("farnaa"), "html.parser")
    node = soup.select_one('script[type="application/ld+json"]')
    data = json.loads(node.string)
    data["additionalProperty"].append(
        {"name": schema_label, "value": "Apple GPU (6-core graphics)"}
    )
    node.string = json.dumps(data)
    dom = (
        f'<div class="specification-item"><div class="specification-label">{dom_label}</div>'
        '<div class="specification-value">Ceramic Shield glass (2024 gen)</div></div>'
        '<div class="specification-item"><div class="specification-label">حافظه ram</div>'
        '<div class="specification-value">12 گیگابایت</div></div>'
    )
    source = SimpleNamespace(adapter="farnaa", config={})
    record = next(
        FarnaaCrawler(source).parse_html(
            str(soup) + dom,
            "https://farnaa.com/product/43540/mobile/a56",
            {"category": "phone"},
        )
    )
    assert "gpu" not in record["attributes"]
    assert "ram_gb" not in record["attributes"]
    assert "ram_gb" in record["attributes"]["identity_conflicts"]
    evidence = record["_retailer_evidence"]
    for field, values in (
        ("gpu", {"Apple GPU (6-core graphics)", "Ceramic Shield glass (2024 gen)"}),
        ("ram_gb", {"8 گیگابایت", "12 گیگابایت"}),
    ):
        claims = evidence["field_evidence"][field]
        assert claims["status"] == "conflict"
        assert {item["raw"] for item in claims["observations"]} == values
        assert any(item["source"].startswith("jsonld.") for item in claims["observations"])
        assert any(item["source"].startswith("dom.") for item in claims["observations"])
    assert len(evidence["properties"]) == 5


def test_bounded_gzip_valid_and_size_limit():
    payload = gzip.compress(b"<xml>" + b"a" * 1000 + b"</xml>")
    assert bounded_gzip(payload, 1011) == b"<xml>" + b"a" * 1000 + b"</xml>"
    with pytest.raises(CrawlError, match="size limit"):
        bounded_gzip(payload, 100)


def test_source_image_paths_with_persian_spaces_are_encoded_without_weakening_url_validation():
    from ingestion.retailers import image_url
    from web.url_safety import safe_http_url

    url = image_url("https://www.technolife.com/", "/image/گوشی با لوگو.png")
    assert " " not in url and "%20" in url
    assert safe_http_url(url) == url
    assert image_url("https://www.technolife.com/", "") == ""


@pytest.mark.parametrize(
    "payload", [b"invalid", gzip.compress(b"xml")[:-3], gzip.compress(b"a") + gzip.compress(b"b")]
)
def test_invalid_truncated_and_concatenated_gzip_fail_closed(payload):
    with pytest.raises(CrawlError):
        bounded_gzip(payload, 1000)


@pytest.mark.django_db
@pytest.mark.parametrize("complete", [True, False])
def test_complete_page_withdraws_missing_offer_but_partial_import_preserves_it(complete):
    from django.utils import timezone

    from catalog.models import ReviewTask

    Category.objects.create(slug="phone", name="phone")
    store = Store.objects.create(slug="farnaa", name="Farnaa")
    source = Source.objects.create(
        key="farnaa", store=store, adapter="farnaa", base_url="https://farnaa.com"
    )
    original = parsed("farnaa")
    before = timezone.now() - timedelta(hours=1)
    variant = ingest_record(source, original, observed_at=before)[0]
    offer = variant.offers.get()
    first = offer.observations.get()
    ReviewTask.objects.create(variant=variant, reason="missing identity")
    changed = deepcopy(original)
    changed["_variants_complete"] = complete
    changed["variants"][0]["external_id"] = "replacement-seller"
    changed["variants"][0]["price"] = 110000000
    ingest_record(source, changed)
    variant.refresh_from_db()
    offer.refresh_from_db()
    assert variant.is_current is (not complete)
    assert (offer.availability == "discontinued") is complete
    assert variant.reviews.filter(status="pending").exists() is (not complete)
    first.refresh_from_db()
    assert first.price_toman == 105999000 and first.availability == "in_stock"
    assert first.conditions["price_kind"] == "unknown"
    # Preserve the raw observed amount even when its payment mode is unknown.
    assert first.snapshot.raw_data["variants"][0]["price"] == 105999000
    if complete:
        assert offer.observations.count() == 2
        # A returning merchant SKU receives a new revision; old evidence survives.
        returned = ingest_record(source, original)[0]
        assert returned.pk != variant.pk and returned.revision == 2


def test_missing_seller_state_is_not_reported_as_known_unavailability():
    source = SimpleNamespace(adapter="farnaa", config={})
    html = page("farnaa").replace("var variants", "var renamed_state")
    with pytest.raises(CrawlError, match="variant state"):
        list(
            FarnaaCrawler(source).parse_html(
                html, "https://farnaa.com/product/43540/mobile/a56", {"category": "phone"}
            )
        )


def test_farnaa_ignores_computed_recommendation_variants():
    source = SimpleNamespace(adapter="farnaa", config={})
    html = (
        "<script>var variants = Array.isArray(item.variants) ? item.variants : [];</script>"
        + page("farnaa")
    )
    offers = next(
        FarnaaCrawler(source).parse_html(
            html, "https://farnaa.com/product/43540/mobile/a56", {"category": "phone"}
        )
    )["variants"]
    assert offers[0]["price"] == 105999000


@pytest.mark.django_db
def test_farnaa_uses_first_full_size_gallery_image_for_exact_color_option():
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="farnaa", name="Farnaa")
    source = Source.objects.create(
        key="farnaa", store=store, adapter="farnaa", base_url="https://farnaa.com"
    )
    soup = BeautifulSoup(page("farnaa"), "html.parser")
    script = next(node for node in soup.find_all("script") if "var variants" in node.get_text())
    raw = [
        {
            "VariantId": 1,
            "ProductOptionId": 4,
            "ProductOption": "green",
            "SellerPrice": 12,
            "Count": 1,
        },
        {
            "VariantId": 2,
            "ProductOptionId": 6,
            "ProductOption": "white",
            "SellerPrice": 15,
            "Count": 1,
        },
        {
            "VariantId": 3,
            "ProductOptionId": 8,
            "ProductOption": "gray",
            "SellerPrice": 17,
            "Count": 1,
        },
    ]
    script.string = "var variants = " + json.dumps(raw) + ";"
    gallery = """<div id="big-pic">
        <div class="item"><img src="/generic.webp"></div>
        <div class="item" data="6"><img src="/white.webp"></div>
        <div class="item" data="4"><img src="/green.webp"></div>
        <div class="item" data="4"><img src="/green-detail.webp"></div>
        <div class="item" data="80"><img src="/unrelated.webp"></div>
    </div>"""
    record = next(
        FarnaaCrawler(source).parse_html(
            str(soup) + gallery,
            "https://farnaa.com/product/43540/mobile/a56",
            {"category": "phone"},
        )
    )
    rows = ingest_record(source, record)
    assert [(v.offers.get().color, v.image_url, v.image_color_confirmed) for v in rows] == [
        ("سبز", "https://farnaa.com/green.webp", True),
        ("سفید", "https://farnaa.com/white.webp", True),
        ("خاکستری", "https://media.farnaa.com/media/a56.webp", False),
    ]
    assert record["variants"][0]["_image_evidence"]["product_option_id"] == "4"


def test_technolife_resolves_color_images_by_color_value_and_code():
    soup = BeautifulSoup(page("technolife"), "html.parser")
    node = soup.select_one("script#__NEXT_DATA__")
    state = json.loads(node.string)
    data = state["props"]["pageProps"]["dehydratedState"]["queries"][0]["state"]["data"]
    black = {"value": "black", "code": "#000000"}
    white = {"value": "white", "code": "#ffffff"}
    data["seller_items_component"] = [
        {"color": black, "seller_items": [{"_id": "black", "price": 12, "available": 1}]},
        {"color": white, "seller_items": [{"_id": "white", "price": 15, "available": 1}]},
    ]
    data["product_info"]["color_items"] = [
        {"color": black, "image": {"image": "/image/black.png"}},
        {"color": white, "image": {"image": "/image/white.png"}},
    ]
    node.string = json.dumps(state)
    source = SimpleNamespace(adapter="technolife", config={})
    record = next(
        TechnolifeCrawler(source).parse_html(
            str(soup), "https://www.technolife.com/product-99485/", {"category": "phone"}
        )
    )
    assert [
        (v["color"], v["image_url"], v["_image_color_confirmed"]) for v in record["variants"]
    ] == [
        ("مشکی", "https://www.technolife.com/image/black.png", True),
        ("سفید", "https://www.technolife.com/image/white.png", True),
    ]


def _technolife_with_seller_groups(groups, color_items=None):
    soup = BeautifulSoup(page("technolife"), "html.parser")
    node = soup.select_one("script#__NEXT_DATA__")
    state = json.loads(node.string)
    data = state["props"]["pageProps"]["dehydratedState"]["queries"][0]["state"]["data"]
    data["seller_items_component"] = groups
    if color_items is not None:
        data["product_info"]["color_items"] = color_items
    node.string = json.dumps(state)
    source = SimpleNamespace(adapter="technolife", config={})
    return list(
        TechnolifeCrawler(source).parse_html(
            str(soup), "https://www.technolife.com/product-99485/", {"category": "phone"}
        )
    )


@pytest.mark.parametrize("groups", [None, {}, [{}], [{"seller_items": None}]])
def test_incomplete_technolife_seller_state_cannot_withdraw_existing_offers(groups):
    with pytest.raises(CrawlError, match="seller (state|group)"):
        _technolife_with_seller_groups(groups)


@pytest.mark.parametrize("conflicting_field", ["price", "color"])
def test_technolife_rejects_same_offer_identifier_with_conflicting_claims(conflicting_field):
    first = {
        "color": {"value": "black"},
        "seller_items": [{"_id": "same-offer", "price": 10000000, "available": 2}],
    }
    second = deepcopy(first)
    if conflicting_field == "price":
        second["seller_items"][0]["price"] = 20000000
    else:
        second["color"]["value"] = "white"
    with pytest.raises(CrawlError, match="duplicate seller identifier.*conflicting"):
        _technolife_with_seller_groups([first, second])


def test_technolife_exact_duplicate_offer_is_deduplicated_without_losing_price():
    group = {
        "color": {"value": "black"},
        "seller_items": [{"_id": "same-offer", "price": 10000000, "available": 2}],
    }
    records = _technolife_with_seller_groups([group, deepcopy(group)])
    assert len(records) == 1
    assert len(records[0]["variants"]) == 1
    offer = records[0]["variants"][0]
    assert offer["external_id"] == "same-offer"
    assert offer["price"] == 10000000 and offer["color"] == "مشکی"
    assert offer["availability"] == "in_stock"


def test_technolife_shared_image_is_not_confirmed_for_distinct_colors():
    black, white = {"value": "مشکی", "code": "#000000"}, {"value": "white", "code": "#ffffff"}
    records = _technolife_with_seller_groups(
        [
            {"color": black, "seller_items": [{"_id": "black", "price": 12, "available": 1}]},
            {"color": white, "seller_items": [{"_id": "white", "price": 15, "available": 0}]},
        ],
        [{"color": color, "image": {"image": "/image/shared.png"}} for color in (black, white)],
    )
    variants = records[0]["variants"]
    assert [(v["external_id"], v["color"], v["price"], v["availability"]) for v in variants] == [
        ("black", "مشکی", 12, "in_stock"),
        ("white", "سفید", 15, "out_of_stock"),
    ]
    assert all(not v.get("_image_color_confirmed") for v in variants)


def test_technolife_group_and_seller_color_conflict_is_unresolved():
    records = _technolife_with_seller_groups(
        [
            {
                "color": {"value": "black"},
                "seller_items": [{"_id": "offer", "price": 12, "available": 1, "color": "white"}],
            }
        ],
        [{"color": {"value": "black"}, "image": {"image": "/image/black.png"}}],
    )
    variant = records[0]["variants"][0]
    assert variant["color"] == "" and variant["_color_evidence"]["status"] == "conflict"
    assert variant["external_id"] == "offer" and variant["price"] == 12
    assert not variant.get("_image_color_confirmed")


def _farnaa_color_options(offers, gallery):
    soup = BeautifulSoup(page("farnaa"), "html.parser")
    script = next(node for node in soup.find_all("script") if "var variants" in node.get_text())
    script.string = "var variants = " + json.dumps(offers) + ";"
    return next(
        FarnaaCrawler(SimpleNamespace(adapter="farnaa", config={})).parse_html(
            str(soup) + gallery,
            "https://farnaa.com/product/43540/mobile/a56",
            {"category": "phone"},
        )
    )["variants"]


def test_farnaa_one_option_id_with_competing_colors_cannot_confirm_color_or_image():
    offers = [
        {
            "VariantId": 1,
            "ProductOptionId": 4,
            "ProductOption": "green",
            "SellerPrice": 12,
            "Count": 1,
        },
        {
            "VariantId": 2,
            "ProductOptionId": 4,
            "ProductOption": "white",
            "SellerPrice": 15,
            "Count": 1,
        },
    ]
    variants = _farnaa_color_options(
        offers, '<div id="big-pic"><div class="item" data="4"><img src="/green.webp"></div></div>'
    )
    assert [(v["external_id"], v["price"], v["color"]) for v in variants] == [
        ("1", 12, ""),
        ("2", 15, ""),
    ]
    assert all(
        v["_color_evidence"]["status"] == "conflict" and not v.get("_image_color_confirmed")
        for v in variants
    )


def test_farnaa_aliases_are_equivalent_but_shared_different_color_photo_is_unconfirmed():
    offers = [
        {
            "VariantId": 1,
            "ProductOptionId": 4,
            "ProductOption": "black",
            "SellerPrice": 12,
            "Count": 1,
        },
        {
            "VariantId": 2,
            "ProductOptionId": 4,
            "ProductOption": "سیاه",
            "SellerPrice": 15,
            "Count": 1,
        },
        {
            "VariantId": 3,
            "ProductOptionId": 6,
            "ProductOption": "white",
            "SellerPrice": 18,
            "Count": 2,
        },
    ]
    variants = _farnaa_color_options(
        offers,
        '<div id="big-pic"><div class="item" data="4"><img src="/shared.webp"></div><div class="item" data="6"><img src="/shared.webp"></div></div>',
    )
    assert [v["color"] for v in variants] == ["مشکی", "مشکی", "سفید"]
    assert all(v["_color_evidence"]["status"] == "observed" for v in variants)
    assert all(not v.get("_image_color_confirmed") for v in variants)


@pytest.mark.parametrize(
    "raw_color,expected", [("مشکی، سفید", ""), ("Black or White", ""), ("مشکی - آبی", "مشکی - آبی")]
)
def test_selected_farnaa_option_distinguishes_alternatives_and_compound_colorway(
    raw_color, expected
):
    variants = _farnaa_color_options(
        [
            {
                "VariantId": 1,
                "ProductOptionId": 4,
                "ProductOption": raw_color,
                "SellerPrice": 12,
                "Count": 1,
            }
        ],
        '<div id="big-pic"><div class="item" data="4"><img src="/selected.webp"></div></div>',
    )
    assert variants[0]["color"] == expected
    assert bool(variants[0].get("_image_color_confirmed")) == bool(expected)


def test_model_name_does_not_supply_unobserved_manufacturer_or_package_facts():
    crawler = TechnolifeCrawler(SimpleNamespace(adapter="technolife", config={}))

    def record(title, model):
        return crawler.record(
            url="https://www.technolife.com/product-1/",
            external_id="1",
            title=title,
            brand="Xiaomi",
            model=model,
            category="network",
            properties={},
            image="",
            variants=[],
            evidence={},
        )

    for title, model in [
        ("روتر شیائومی مدل AX1500", "AX1500"),
        ("روتر AX1500 بسته دو عددی", "AX1500"),
        ("Router AX1500 bundle", "AX1500"),
        ("Router AX3000", "AX3000"),
    ]:
        result = record(title, model)
        assert "pack_count" not in result["attributes"]
        assert "network_standard" not in result["attributes"]
        assert "package" not in result["attributes"]
        assert "manufacturer_reference" not in result["_retailer_evidence"]


@pytest.mark.parametrize("multiple", [False, True])
def test_retailer_description_evidence_stays_with_selected_offer(multiple):
    soup = BeautifulSoup(page("farnaa"), "html.parser")
    script = soup.select_one('script[type="application/ld+json"]')
    product = json.loads(script.string)
    product["description"] = "<p>وضعیت رجیستری: رجیستر نشده</p>"
    script.string.replace_with(json.dumps(product))
    if multiple:
        state_script = next(
            item for item in soup.find_all("script") if "var variants" in (item.string or "")
        )
        offers, _ = json.JSONDecoder().raw_decode(
            state_script.string.split("var variants = ", 1)[1]
        )
        offers[0]["description"] = "وضعیت رجیستری: رجیستر شده"
        offers.append({**offers[0], "VariantId": 99111, "description": "توضیح عمومی"})
        state_script.string.replace_with("var variants = " + json.dumps(offers) + ";")
    source = SimpleNamespace(adapter="farnaa", base_url="https://farnaa.com", config={})
    record = next(
        FarnaaCrawler(source).parse_html(
            str(soup), "https://farnaa.com/product/43540/mobile/a56", {"category": "phone"}
        )
    )
    variants = record["variants"]
    registrations = [
        [
            claim["value"]
            for claim in variant.get("_selected_identity", [])
            if claim["field"] == "registration"
        ]
        for variant in variants
    ]
    if multiple:
        assert registrations == [["registered"], []]
        assert all(
            "product_schema.description" not in section["source"]
            for variant in variants
            for section in variant.get("_selected_text", [])
        )
    else:
        assert registrations == [["unregistered"]]
        assert variants[0]["_selected_text"][0]["text"] == "وضعیت رجیستری: رجیستر نشده"


@pytest.mark.django_db
def test_page_package_properties_never_certify_multiple_selected_retailer_options():
    from ingestion.identity_evidence import selected_claim

    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(slug="farnaa-packages", name="Seller")
    source = Source.objects.create(
        store=store,
        key="farnaa-packages",
        adapter="farnaa",
        base_url="https://farnaa.com",
        config={"allow_structured_identity": True},
    )
    variants = [
        {
            "external_id": "selected",
            "price": 100,
            "currency": "IRT",
            "_selected_identity": [selected_claim("package_signature", "cable", "offer.box")],
        },
        {"external_id": "other", "price": 200, "currency": "IRT"},
    ]
    raw = FarnaaCrawler(source).record(
        url="https://farnaa.com/product/1",
        external_id="page",
        title="Example X",
        brand="example",
        model="x",
        category="phone",
        properties={"package": "standard", "اقلام همراه": "cable, adapter", "pack_count": 1},
        image="",
        variants=variants,
        evidence={},
    )
    assert not ({"package", "package_signature", "pack_count"} & set(raw["attributes"]))
    first, second = ingest_record(source, raw)
    assert first.attributes["package_signature"] == "cable"
    assert "package_signature" not in second.attributes
    assert "package" not in second.attributes and "pack_count" not in second.attributes
