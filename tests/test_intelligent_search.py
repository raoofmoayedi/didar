from io import StringIO
from urllib.parse import urlencode

import numpy as np
import pytest
from django.core.management import call_command
from django.urls import reverse
from PIL import Image

from catalog.management.commands import index_search_images
from catalog.models import (
    CatalogProduct,
    Category,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from catalog.services import query_intent, visual_search
from catalog.services import search as search_service
from catalog.services.search import parse_query, search_products
from matching.llm import AdjudicationUnavailable

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("model_scale", [None, 1, 1000000])
def test_short_colloquial_toman_uses_observed_category_price_band(
    settings, monkeypatch, model_scale
):
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="Shop", slug="short-budget")
    source = Source.objects.create(store=store, key="short-budget", base_url="https://shop.example")
    offers = []
    for i, price in enumerate((90_000_000, 110_000_000)):
        page = RetailerProductPage.objects.create(
            source=source, external_id=str(i), url=f"https://shop.example/{i}"
        )
        variant = RetailerVariant.objects.create(
            page=page, category=category, title=f"گوشی نمونه {i}",
            model=f"sample {i}", identity_hash=str(i),
        )
        offers.append(Offer.objects.create(
            variant=variant, seller=store, price_toman=price,
            availability="in_stock", price_kind="cash",
        ))
    settings.SEARCH_LLM_ENABLED = model_scale is not None
    controls = {
        "filters": {"category": "phone"},
        "budget": {
            "phrase": "زیر 100 تومن", "lower": None,
            "upper": {"number": "100", "scale": model_scale, "currency": "toman",
                      "inclusive": False},
        },
    } if model_scale is not None else {}
    monkeypatch.setattr(search_service, "interpret_search_controls", lambda *a, **k: controls)
    result = search_products("گوشی زیر 100 تومن")
    assert result.search_filters["max_price"] == 99_999_999
    assert [offer.pk for offer in result.source_offers] == [offers[0].pk]
    assert search_service._colloquial_scale("phone", "100", " تومان") == 1


def test_budget_requires_the_same_current_offer_and_uses_integer_toman(client):
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="فروشگاه", slug="shop")
    source = Source.objects.create(store=store, key="shop", base_url="https://shop.example")
    page = RetailerProductPage.objects.create(source=source, external_id="p", url="https://shop.example/p")
    product = CatalogProduct.objects.create(
        category=category, title="گوشی Z", model="Z", identity_key="z"
    )
    variant = RetailerVariant.objects.create(
        page=page, category=category, title=product.title, identity_hash="z", product=product
    )
    Offer.objects.create(
        variant=variant,
        seller=store,
        price_toman=1_800_000,
        availability="out_of_stock",
        registration="registered",
    )
    second = Store.objects.create(name="فروشگاه دوم", slug="second")
    current = Offer.objects.create(
        variant=variant, seller=second, price_toman=2_000_000, registration="registered"
    )
    query = "گوشی زیر دو میلیون تومان"
    assert parse_query(query)["max_price"] == 2_000_000
    assert parse_query("گوشی تا بیست میلیون ریال")["max_price"] == 2_000_000
    assert client.get(reverse("api_search"), {"q": query}).json()["count"] == 0
    assert search_products("گوشی تا دو میلیون")[0].display_offer.pk == current.pk
    current.price_toman = 1_990_000
    current.save()
    assert search_products(query)[0].display_offer.pk == current.pk


def test_llm_budget_understands_informal_and_misspelled_limits(client, settings, monkeypatch):
    settings.SEARCH_LLM_ENABLED = True
    settings.LLM_PROVIDER = "ollama"
    settings.LLM_MODEL = "local-model"
    settings.LLM_BASE_URL = "http://127.0.0.1:11434"
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="فروشگاه", slug="shop")
    source = Source.objects.create(store=store, key="shop", base_url="https://shop.example")
    offers = []
    for index, (model, storage, price, stock) in enumerate(
        (
            ("iPhone 17 Pro", 256, 99_000_000, "in_stock"),
            ("iPhone 17 Pro", 256, 100_000_000, "in_stock"),
            ("iPhone 17 Pro", 256, 101_000_000, "in_stock"),
            ("iPhone 17 Pro", 512, 90_000_000, "in_stock"),
            ("iPhone 17 Pro Max", 256, 90_000_000, "in_stock"),
            ("iPhone 17 Pro", 256, 90_000_000, "out_of_stock"),
        )
    ):
        page = RetailerProductPage.objects.create(
            source=source, external_id=str(index), url=f"https://shop.example/{index}"
        )
        variant = RetailerVariant.objects.create(
            page=page,
            category=category,
            title=model,
            model=model,
            brand="apple",
            attributes={"storage_gb": storage},
            identity_hash=str(index),
        )
        offers.append(
            Offer.objects.create(
                variant=variant, seller=store, price_toman=price, availability=stock
            )
        )
    calls = []

    def request(configuration, payload, system, validate, schema, **options):
        calls.append(payload)
        assert options["schema_name"] == "search_controls"
        phrase = payload["query"].split("گیگ ", 1)[1]
        number = "1000" if "1000" in phrase else "صد" if "صد" in phrase else "100"
        upper = {
            "number": number,
            "scale": 1_000_000,
            "currency": "rial" if "ریاله" in phrase else "toman",
            "inclusive": not phrase.startswith("زیر"),
        }
        lower = None
        if phrase.startswith("بین"):
            lower = {**upper, "number": "99", "inclusive": True}
        return validate(
            {
                "sort": "",
                "sort_phrase": "",
                "budget": {"lower": lower, "upper": upper, "phrase": phrase},
            }
        ), 20

    monkeypatch.setattr(query_intent, "request_structured_json", request)
    for query, expected in (
        ("آیفون ۱۷ پرو ۲۵۶ گیگ زیر صد ملیون", [offers[0].pk]),
        ("آیفون ۱۷ پرو ۲۵۶ گیگ بودجم حدود صد میلیونه", [offers[0].pk, offers[1].pk]),
        ("آیفون ۱۷ پرو ۲۵۶ گیگ بودجم ۱۰۰۰ میلیون ریاله", [offers[0].pk, offers[1].pk]),
        ("آیفون ۱۷ پرو ۲۵۶ گیگ زیر ۱۰۰ میلیون", [offers[0].pk]),
        ("آیفون ۱۷ پرو ۲۵۶ گیگ بین ۹۹ تا ۱۰۰ میلیون", [offers[0].pk, offers[1].pk]),
    ):
        assert [offer.pk for offer in search_products(query).source_offers] == expected
    assert len(calls) == 5
    response = client.get(reverse("search"), {"q": "آیفون ۱۷ پرو ۲۵۶ گیگ بین ۹۹ تا ۱۰۰ میلیون"})
    price_chip = next(
        chip for chip in response.context["query_filter_chips"] if chip["key"] == "min_price"
    )
    assert price_chip["value"] == "99,000,000 تا 100,000,000 تومان"
    settings.SEARCH_LLM_ENABLED = False
    response = client.get(
        reverse("search")
        + "?"
        + urlencode([*price_chip["hidden"], ("min_price", 100_000_000), ("max_price", 110_000_000)])
    )
    assert {offer.pk for offer in response.context["source_offer_page"]} == {
        offers[1].pk,
        offers[2].pk,
    }
    assert len(calls) == 5


@pytest.mark.parametrize(
    "phrase,number,scale,currency",
    [
        ("زیر 100 میلیون", "10", 1_000_000, "toman"),
        ("زیر 100 میلیون", "100", 1000, "toman"),
        ("زیر 100 میلیون", "100", 1_000_000, "rial"),
        ("iphone 17 pro 256 گیگ زیر 100 میلیون", "100", 1_000_000, "toman"),
    ],
)
def test_llm_budget_discards_ungrounded_claims(
    settings, monkeypatch, phrase, number, scale, currency
):
    settings.SEARCH_LLM_ENABLED = True
    intent = {
        "phrase": phrase,
        "lower": None,
        "upper": {"number": number, "scale": scale, "currency": currency, "inclusive": False},
    }
    monkeypatch.setattr(search_service, "interpret_budget", lambda query: intent)
    query = "iphone 17 pro 256 گیگ زیر 100 میلیون"
    assert search_service._price_intent(query) is None
    assert parse_query(query)["max_price"] == 100_000_000


def test_llm_budget_rejects_partial_range(settings, monkeypatch):
    settings.SEARCH_LLM_ENABLED = True
    intent = {
        "phrase": "تا 100 میلیون",
        "lower": None,
        "upper": {"number": "100", "scale": 1_000_000, "currency": "toman", "inclusive": True},
    }
    monkeypatch.setattr(search_service, "interpret_budget", lambda query: intent)
    assert search_service._price_intent("گوشی از 90 میلیون تا 100 میلیون") is None
    assert search_service._price_intent("گوشی بین 90 تا 100 میلیون") is None
    assert "max_price" not in parse_query("گوشی بین 90 تا 100 میلیون")


def test_llm_budget_preserves_clear_limit_on_omitted_or_reversed_intent(settings, monkeypatch):
    settings.SEARCH_LLM_ENABLED = True
    query = "گوشی زیر 100 میلیون"
    for intent in (
        {"phrase": "", "lower": None, "upper": None},
        {
            "phrase": "زیر 100 میلیون",
            "lower": {"number": "100", "scale": 1_000_000, "currency": "toman", "inclusive": False},
            "upper": None,
        },
    ):
        monkeypatch.setattr(search_service, "interpret_budget", lambda query: intent)
        assert search_service._price_intent(query) is None
        assert parse_query(query)["max_price"] == 100_000_000


def test_exact_model_search_understands_store_region_suffix_without_mixing_capacity(client):
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="فروشگاه", slug="shop")
    source = Source.objects.create(store=store, key="shop", base_url="https://shop.example")
    models = [
        ("iPhone 17 Pro ZAA", 256),
        ("iPhone 17 Pro CH/A", 256),
        ("iPhone 17 Pro ZAA", 512),
        ("iPhone 17 Pro Max ZAA", 256),
    ]
    offers = []
    for index, (model, storage) in enumerate(models):
        page = RetailerProductPage.objects.create(
            source=source, external_id=str(index), url=f"https://shop.example/{index}"
        )
        variant = RetailerVariant.objects.create(
            page=page,
            category=category,
            title=model,
            model=model,
            brand="apple",
            attributes={"storage_gb": storage},
            identity_hash=str(index),
        )
        offers.append(Offer.objects.create(variant=variant, seller=store, price_toman=1_000_000))
    assert [o.pk for o in search_products("آیفون ۱۷ پرو ۲۵۶ گیگ").source_offers] == [
        offers[0].pk,
        offers[1].pk,
    ]
    assert [o.pk for o in search_products("آیفون ۱۷ پرو ZA/A ۲۵۶ گیگ").source_offers] == [
        offers[0].pk
    ]
    response = client.get(reverse("api_search"), {"q": "آیفون ۱۷ پرو ۲۵۶ گیگ"}).json()
    assert response["model_query"] and response["source_offer_count"] == 2


def test_search_filter_chips_edit_and_remove_inferred_constraints(client, settings):
    settings.SEARCH_LLM_ENABLED = False
    settings.SEARCH_VISUAL_ENABLED = False
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="فروشگاه", slug="shop")
    source = Source.objects.create(store=store, key="shop", base_url="https://shop.example")
    offers = []
    for index, (storage, price, color) in enumerate(
        [
            (256, 90_000_000, "مشکی"),
            (512, 90_000_000, "مشکی"),
            (512, 110_000_000, "مشکی"),
            (512, 90_000_000, "سفید"),
            (256, 95_000_000, "مشکی"),
        ]
    ):
        page = RetailerProductPage.objects.create(
            source=source, external_id=str(index), url=f"https://shop.example/{index}"
        )
        model = "iPhone 17 Pro Max" if index == 4 else "iPhone 17 Pro"
        variant = RetailerVariant.objects.create(
            page=page,
            category=category,
            title=model,
            model=model,
            brand="apple",
            attributes={"storage_gb": storage},
            identity_hash=str(index),
        )
        offers.append(
            Offer.objects.create(
                variant=variant,
                seller=store,
                price_toman=price,
                color=color,
                availability="in_stock",
            )
        )

    def chips(response):
        assert response.status_code == 200
        return {chip["key"]: chip for chip in response.context["query_filter_chips"]}

    def result_ids(response):
        return {offer.pk for offer in response.context["source_offer_page"]}

    def edit(chip, **values):
        return client.get(reverse("search") + "?" + urlencode([*chip["hidden"], *values.items()]))

    response = client.get(reverse("search"), {"q": "آیفون ۱۷ پرو ۲۵۶ گیگ مشکی زیر ۱۰۰ میلیون"})
    assert result_ids(response) == {offers[0].pk}
    initial = chips(response)
    assert initial["q"]["value"] == "iphone 17 pro"
    assert initial["category"]["value"] == "موبایل"
    assert initial["storage_gb"]["value"] == 256
    assert initial["min_price"]["value"] == "تا 99,999,999 تومان"
    assert initial["color"]["value"] == "مشکی"
    assert initial["q"]["fields"][0].value() == "iphone 17 pro"
    changed_model = edit(initial["q"], q="iphone 17 pro max")
    assert result_ids(changed_model) == {offers[4].pk}
    assert chips(changed_model)["storage_gb"]["value"] == 256
    assert chips(changed_model)["color"]["value"] == "مشکی"
    assert chips(changed_model)["min_price"]["value"] == initial["min_price"]["value"]
    response = edit(initial["storage_gb"], storage_gb=512)
    assert result_ids(response) == {offers[1].pk}
    response = edit(chips(response)["min_price"], max_price=120_000_000)
    assert result_ids(response) == {offers[1].pk, offers[2].pk}
    response = client.get(chips(response)["color"]["remove_url"])
    assert result_ids(response) == {offers[1].pk, offers[2].pk, offers[3].pk}
    assert "color" not in chips(response)
    response = client.get(chips(response)["storage_gb"]["remove_url"])
    assert result_ids(response) == {offer.pk for offer in offers[:4]}
    assert "storage_gb" not in chips(response)
    response = client.get(chips(response)["min_price"]["remove_url"])
    assert "min_price" not in chips(response)
    assert result_ids(response) == {offer.pk for offer in offers[:4]}


def test_macbook_chip_search_uses_part_number_catalog_entries_and_specifications(client):
    category = Category.objects.create(slug="laptop", name="لپ‌تاپ")
    store = Store.objects.create(name="فروشگاه", slug="shop")
    source = Source.objects.create(store=store, key="shop", base_url="https://shop.example")
    samples = [
        ("Pro", "M5", "mde34", 1024),
        ("Pro", "M5 Pro", "mge44", 1024),
        ("Pro", "M4 Pro", "mx2x3", 512),
        ("Air", "M5", "mdve4", 1024),
    ]
    products = []
    for family, chip, part, storage in samples:
        products.append(
            CatalogProduct.objects.create(
                category=category,
                title=f"Apple MacBook {family} {part.upper()}",
                brand="Apple",
                model=part,
                identity_key=part,
                attributes={"cpu": chip.lower(), "storage_gb": storage},
            )
        )
    page = RetailerProductPage.objects.create(
        source=source, external_id="one", url="https://shop.example/one"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        category=category,
        title="لپ تاپ اپل MacBook Pro M5 MDE54",
        brand="apple",
        model="mde54",
        identity_hash="mde54",
        attributes={"cpu": "m5", "storage_gb": 1024},
    )
    offer = Offer.objects.create(variant=variant, seller=store, price_toman=1_000_000)
    search = client.get(reverse("api_search"), {"q": "مک بوک پرو M5"}).json()
    assert {p["id"] for p in search["results"]} == {products[0].pk, products[1].pk}
    assert [o["id"] for o in search["source_offers"]] == [offer.pk]
    assert search_products("مک بوک پرو M5 Pro") == [products[1]]
    assert search_products("MDE34") == [products[0]]
    assert [o.pk for o in search_products("مکبوک ۱ ترابایت").source_offers] == [offer.pk]
    assert not search_products("مک بوک پرو M5 512GB")


def test_short_apple_notebook_family_search_reuses_exact_macbook_matching(client):
    laptop = Category.objects.create(slug="laptop", name="لپ‌تاپ")
    tablet = Category.objects.create(slug="tablet", name="تبلت")
    store = Store.objects.create(name="فروشگاه", slug="short-model-shop")
    source = Source.objects.create(
        store=store, key="short-model-shop", base_url="https://shop.example"
    )

    def product(category, title, model, chip, brand="apple"):
        return CatalogProduct.objects.create(
            category=category,
            brand=brand,
            title=title,
            model=model,
            attributes={"cpu": chip, "storage_gb": 1024},
            identity_key=model,
        )

    air = product(laptop, "Apple MacBook Air MDH74", "mdh74", "m5")
    pro = product(laptop, "Apple MacBook Pro MDE34", "mde34", "m5")
    product(laptop, "Apple MacBook Air M4", "mw123", "m4")
    product(laptop, "Example Air M5", "air m5", "m5", brand="example")
    ipad = product(tablet, "Apple iPad Air M5", "ipad air m5", "m5")
    page = RetailerProductPage.objects.create(
        source=source, external_id="air", url="https://shop.example/air"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        category=laptop,
        title="MacBook Air M5 MDHF4",
        brand="apple",
        model="mdhf4",
        identity_hash="mdhf4",
        attributes={"cpu": "m5", "storage_gb": 1024},
    )
    offer = Offer.objects.create(variant=variant, seller=store, price_toman=1_000_000)

    for query in ("air m5", "M5 Air", "Apple Air M5", "ایر M۵", "خرید ایر M5", "air m5 1TB"):
        for mode in ("hybrid", "lexical", "vector"):
            result = search_products(query, mode=mode)
            assert result.model_query and result == [air]
            assert [row.pk for row in result.source_offers] == [offer.pk]
    assert search_products("pro m5") == [pro]
    assert search_products("ipad air m5") == [ipad]
    assert search_products("air m5", category="tablet") == [ipad]
    payload = client.get(reverse("api_search"), {"q": "air m5"}).json()
    assert [row["id"] for row in payload["results"]] == [air.pk]
    assert [row["id"] for row in payload["source_offers"]] == [offer.pk]


def test_partial_model_search_expands_only_observed_names_and_preserves_editions(
    settings, monkeypatch
):
    phone = Category.objects.create(slug="phone", name="موبایل")

    def product(model, *, brand="xiaomi", title=None, attributes=None):
        return CatalogProduct.objects.create(
            category=phone,
            brand=brand,
            title=title or model,
            model=model,
            identity_key=model,
            attributes=attributes or {},
        )

    note = product("redmi note 14 pro")
    product("redmi note 14 pro plus")
    product("redmi note 13 pro")
    part = product(
        "sm-a556e",
        brand="samsung",
        title="Samsung Galaxy A55 5G",
        attributes={"part_number": "sm-a556e", "network": "5g"},
    )
    product("galaxy a55 pro", brand="samsung")
    assert search_products("redmi 14 pro", mode="lexical") == [note]
    assert search_products("a55") == [part]
    assert search_products("redmi 14 pro max") == []
    store = Store.objects.create(name="فروشگاه", slug="partial-source")
    source = Source.objects.create(
        store=store, key="partial-source", base_url="https://shop.example"
    )
    page = RetailerProductPage.objects.create(
        source=source, external_id="note15", url="https://shop.example/note15"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        category=phone,
        brand="xiaomi",
        title="Redmi Note 15 Pro",
        model="redmi note 15 pro",
        identity_hash="note15",
    )
    offer = Offer.objects.create(variant=variant, seller=store, price_toman=1_000_000)
    assert [row.pk for row in search_products("redmi 15 pro").source_offers] == [offer.pk]

    a24 = product("galaxy a24", brand="samsung")
    s24 = product("galaxy s24", brand="samsung")
    settings.SEARCH_LLM_ENABLED = True
    settings.LLM_PROVIDER = "ollama"
    settings.LLM_MODEL = "local-model"
    settings.LLM_BASE_URL = "http://127.0.0.1:11434"
    calls = []

    def request(configuration, payload, system, validate, schema, **options):
        if options["schema_name"] == "search_controls":
            return validate(
                {
                    "sort": "",
                    "sort_phrase": "",
                    "budget": {"phrase": "", "lower": None, "upper": None},
                }
            ), 10
        assert options["schema_name"] == "search_model_expansion"
        calls.append(payload)
        if payload["query"].endswith("؟"):
            try:
                return validate({"id": 99}), 10
            except ValueError:
                raise AdjudicationUnavailable("invalid") from None
        selected = next(int(i) for i, value in payload["options"].items() if "galaxy s 24" in value)
        return validate({"id": selected}), 10

    monkeypatch.setattr(query_intent, "request_structured_json", request)
    assert search_products("galaxy 24", mode="hybrid") == [s24]
    assert len(calls) == 1 and len(calls[0]["options"]) == 2
    assert search_products("galaxy a24", mode="hybrid") == [a24]
    assert len(calls) == 1
    assert search_products("galaxy 24؟", mode="hybrid") == []
    assert len(calls) == 2


def test_explicit_smartphone_search_filters_basic_phones_and_ranks_recorded_specs():
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="فروشگاه", slug="shop")
    source = Source.objects.create(store=store, key="shop", base_url="https://shop.example")
    offers = []
    for index, specs in enumerate(
        ({"ram_gb": 0.032, "storage_gb": 0.032}, {}, {"screen_inches": 6.5, "storage_gb": 64})
    ):
        page = RetailerProductPage.objects.create(
            source=source, external_id=str(index), url=f"https://shop.example/{index}"
        )
        variant = RetailerVariant.objects.create(
            page=page,
            category=category,
            title=f"گوشی Q{index}",
            identity_hash=str(index),
            attributes=specs,
        )
        offers.append(Offer.objects.create(variant=variant, seller=store, price_toman=100 + index))
    assert search_products("گوشی").source_offers == offers
    assert search_products("من دنبال یک گوشی موبایل هوشمند می‌گردم").source_offers == [
        offers[2],
        offers[1],
    ]
    assert parse_query("گلکسی A56")["category"] == "phone"
    assert parse_query("گلکسی تب A9")["category"] == "tablet"


def test_visual_search_retrieves_untitled_features_and_respects_offer_scope(
    client, settings, tmp_path, monkeypatch
):
    settings.DATA_DIR = tmp_path
    settings.SEARCH_VISUAL_ENABLED = True
    settings.SEARCH_VISUAL_TEXT_MODEL = settings.SEARCH_VISUAL_IMAGE_MODEL = str(tmp_path)
    photo_storage = tmp_path / "product-images"
    photo_storage.mkdir()
    category = Category.objects.create(slug="accessories", name="لوازم جانبی")
    store = Store.objects.create(name="فروشگاه", slug="shop")
    source = Source.objects.create(store=store, key="shop", base_url="https://shop.example")

    def listing(index, *, product=None, price=1_000_000, available="in_stock", black=False):
        url = f"https://shop.example/{index}.png"
        page = RetailerProductPage.objects.create(source=source, external_id=str(index), url=url)
        variant = RetailerVariant.objects.create(
            page=page,
            category=category,
            title=f"Pointer {index}",
            model=f"Pointer {index}",
            image_url=url,
            product=product,
            identity_hash=f"hash-{index}",
        )
        photo = photo_storage / f"{visual_search.image_id(url)}.png"
        Image.new("RGB", (12, 12), ("black" if black else "white")).save(photo)
        offer = Offer.objects.create(
            variant=variant,
            seller=store,
            price_toman=price,
            availability=available,
        )
        return offer, photo

    def vector(i):
        return np.eye(2, visual_search.DIMENSIONS, dtype=np.float32)[i]

    class Encoder:
        def encode(self, values, **kwargs):
            return [
                vector(0)
                if isinstance(value, str) or value.getpixel((0, 0)) == (0, 0, 0)
                else vector(1)
                for value in values
            ]

    monkeypatch.setattr(index_search_images, "load_encoder", lambda _: Encoder())
    monkeypatch.setattr(visual_search, "load_encoder", lambda _: Encoder())
    product = CatalogProduct.objects.create(
        title="Pointer Z", category=category, identity_key="z", model="Pointer Z"
    )
    listing(1, product=product, black=True)
    unlinked, photo = listing(2, black=True)
    listing(3)
    listing(4, available="unknown", black=True)
    listing(5, price=2_500_000, black=True)
    listing(6, available="out_of_stock", black=True)
    _, corrupt = listing(7)
    corrupt.write_bytes(b"not a photo")
    output = StringIO()
    call_command("index_search_images", stdout=output)
    assert "indexed=6" in output.getvalue()
    assert "skipped=1" in output.getvalue()
    output = StringIO()
    call_command("index_search_images", stdout=output)
    assert "indexed=0 reused=6" in output.getvalue()

    query = "ماوس مشکی با نوار نور دور بدنه، زیر دو میلیون تومان"
    api = client.get(reverse("api_search"), {"q": query}).json()
    assert [item["id"] for item in api["results"]] == [product.pk]
    assert api["source_offer_count"] == 1
    html = client.get(reverse("search"), {"q": query}).content.decode()
    assert f"/offer/{unlinked.pk}/" in html
    assert "عکس همین رنگ" not in html
    assert CatalogProduct.objects.count() == 1
    Image.new("RGB", (18, 18), "white").save(photo)
    assert not search_products(query).source_offers
    settings.SEARCH_VISUAL_ENABLED = False
    assert search_products(query) == []
    assert [item.pk for item in search_products("Pointer 2").source_offers] == [unlinked.pk]


def test_llm_interpretation_accepts_literal_phrases_only(settings, monkeypatch):
    settings.SEARCH_LLM_ENABLED = True
    settings.LLM_PROVIDER = "ollama"
    settings.LLM_MODEL = "local-model"
    settings.LLM_BASE_URL = "http://127.0.0.1:11434"
    settings.LLM_LOCAL_TIMEOUT = 30
    call = []

    def request(configuration, payload, system, validate, schema, **options):
        call.append(configuration[3])
        value = {
            "product_terms": "ماوس",
            "visual_description": "مشکی با نوار نور دور بدنه",
        }
        try:
            return validate(value), 30
        except ValueError:
            raise AdjudicationUnavailable("invalid") from None

    monkeypatch.setattr(query_intent, "request_structured_json", request)
    text = "ماوس مشکی با نوار نور دور بدنه زیر دو میلیون تومان"
    assert query_intent.interpret_query(text)["visual_description"] == "مشکی با نوار نور دور بدنه"
    assert query_intent.interpret_query("هدفون سفید با نور آبی") == {}
    assert query_intent.interpret_query(text)["product_terms"] == "ماوس"
    assert call == ["ollama", "ollama"]


def test_search_preferences_rank_catalog_evidence_within_the_same_offer_scope(
    client, settings, monkeypatch
):
    settings.SEARCH_LLM_ENABLED = True
    settings.LLM_PROVIDER = "ollama"
    settings.LLM_MODEL = "local-model"
    settings.LLM_BASE_URL = "http://127.0.0.1:11434"
    category = Category.objects.create(slug="audio", name="هدفون و ایرباد")
    store = Store.objects.create(name="فروشگاه", slug="shop")
    source = Source.objects.create(store=store, key="shop", base_url="https://shop.example")

    def listing(key, *, brand="sony", anc=True, price=1_000_000, stock="in_stock"):
        page = RetailerProductPage.objects.create(
            source=source, external_id=key, url=f"https://shop.example/{key}"
        )
        variant = RetailerVariant.objects.create(
            page=page,
            category=category,
            title="هدست " + key,
            brand=brand,
            model=key,
            identity_hash=key,
            attributes={"anc": anc},
        )
        return Offer.objects.create(
            variant=variant, seller=store, price_toman=price, availability=stock
        )

    eligible = listing("eligible")
    listing("unavailable", stock="out_of_stock")
    listing("outside-budget", price=2_100_000)
    listing("other-brand", brand="philips")
    listing("different-spec", anc=False)

    calls = []

    def request(configuration, payload, system, validate, schema, **options):
        calls.append(payload)
        if options["schema_name"] == "search_controls":
            if "زیر دو میلیون تومان" not in payload["query"]:
                return validate(
                    {
                        "sort": "",
                        "sort_phrase": "",
                        "budget": {"phrase": "", "lower": None, "upper": None},
                    }
                ), 30
            return validate(
                {
                    "sort": "",
                    "sort_phrase": "",
                    "budget": {
                        "phrase": "زیر دو میلیون تومان",
                        "lower": None,
                        "upper": {
                            "number": "دو",
                            "scale": 1_000_000,
                            "currency": "toman",
                            "inclusive": False,
                        },
                    },
                    "filters": [{"field": "category", "value": "audio", "phrase": "هدفون"}],
                    "purpose": "که صدای محیط رو کم کنه",
                    "preference_ids": [5],
                }
            ), 30
        return validate({"ids": [5]}), 30

    monkeypatch.setattr(query_intent, "request_structured_json", request)
    query = "هدفون سونی می‌خوام که صدای محیط رو کم کنه زیر دو میلیون تومان"
    url = reverse("api_search")
    response = client.get(url, {"q": query}).json()
    assert [row["id"] for row in response["source_offers"]] == [eligible.pk]
    assert calls[0]["criteria"]["audio"]["5"] == "active noise cancellation (ANC)"
    assert len(calls) == 1
    client.get(url, {"q": "آیفون 17 پرو 256 گیگ برای عکس"})
    assert len(calls) == 2  # One complete interpretation for each query.


def test_search_preferences_unavailable_and_invalid_responses_keep_existing_search(
    client, settings, monkeypatch
):
    settings.SEARCH_LLM_ENABLED = True
    settings.LLM_PROVIDER = "ollama"
    settings.LLM_MODEL = "local-model"
    settings.LLM_BASE_URL = "http://127.0.0.1:11434"
    calls = []

    def request(configuration, payload, system, validate, schema, **options):
        calls.append(payload)
        try:
            if "دویدن" in payload["query"]:
                return validate({"ids": [35], "max_price": 1}), 20
            raise AdjudicationUnavailable("unavailable")
        except ValueError:
            raise AdjudicationUnavailable("invalid") from None

    monkeypatch.setattr(query_intent, "request_structured_json", request)
    for query in ("هدفون برای دویدن", "گوشی برای فیلم دیدن"):
        url = reverse("api_search")
        settings.SEARCH_LLM_ENABLED = False
        baseline = client.get(url, {"q": query}).json()
        settings.SEARCH_LLM_ENABLED = True
        response = client.get(url, {"q": query})
        assert response.status_code == 200
        assert response.json() == baseline
    assert len(calls) == 2
