import pytest
from django.urls import reverse

from catalog.models import CatalogProduct, Category
from catalog.profiles import PROFILES
from catalog.services.search import parse_query, search_products
from catalog.services.search_aliases import (
    BRAND_GROUPS,
    CATEGORY_ALIASES,
    MODEL_ALIASES,
    normalize_search_brand,
    normalize_search_text,
)


@pytest.mark.parametrize("brand,aliases", BRAND_GROUPS.items())
def test_every_declared_brand_has_equivalent_search_spellings(brand, aliases):
    for alias in (brand, *aliases):
        assert normalize_search_brand(alias) == brand
        assert normalize_search_text(alias) == normalize_search_text(brand)


@pytest.mark.parametrize("alias,canonical", [*MODEL_ALIASES.items(), *CATEGORY_ALIASES.items()])
def test_vocabulary_is_idempotent_and_preserves_neighboring_words(alias, canonical):
    normalized = normalize_search_text(alias)
    assert normalized == normalize_search_text(canonical)
    assert normalize_search_text(normalized) == normalized
    assert normalize_search_text("zz" + alias.replace(" ", "") + "zz").startswith("zz")


CATEGORIES = [
    ("phone", "گوشی هوشمند", "mobail", "samsung", "galaxy a57"),
    ("television", "تلوزیون", "smart tv", "gplus", "gtv 43"),
    ("laptop", "نوت بوک", "notebook", "hp", "victus 15 fa2082wm i5 13420h"),
    ("tablet", "تبلت", "tablett", "apple", "ipad 10"),
    ("monitor", "مانیتور گیمینگ", "monitoor", "benq", "gw2480"),
    ("audio", "هندز فری", "hendsfree", "qcy", "t13"),
    ("watch", "ساعت", "saat hooshmand", "apple", "watch series 11 46mm gps"),
    ("console", "کنسول بازی", "konsol", "sony", "playstation 5 slim digital edition"),
    ("camera", "دوربین عکاسی", "durbin", "canon", "eos 850d body"),
    ("network", "مودم روتر", "ruter", "tp-link", "ax1500"),
]


@pytest.fixture
def catalog(db, settings):
    settings.CATALOG_WATCH_MIN_PRICE_TOMAN = 0  # Unpriced fixtures exercise vocabulary only.
    settings.CATALOG_CONSOLE_MIN_PRICE_TOMAN = 0
    settings.CATALOG_NETWORK_ENABLED = True
    settings.CATALOG_CAMERA_ENABLED = True
    rows = {}
    for slug, _, _, brand, model in CATEGORIES:
        category = Category.objects.create(slug=slug, name=PROFILES[slug]["name"])
        rows[slug] = CatalogProduct.objects.create(
            category=category,
            title=f"{brand} {model}",
            brand=brand,
            model=model,
            identity_key=f"coverage-{slug}",
            attributes={},
        )
    return rows


@pytest.mark.parametrize("slug,persian,latin,brand,model", CATEGORIES)
def test_all_ten_categories_work_in_search_and_api(
    catalog, client, slug, persian, latin, brand, model
):
    for query in (persian, latin):
        assert parse_query(query)["category"] == slug
        assert [p.pk for p in search_products(query)] == [catalog[slug].pk]
        payload = client.get(reverse("api_search"), {"q": query}).json()
        assert [row["id"] for row in payload["results"]] == [catalog[slug].pk]
    alias = BRAND_GROUPS[brand][0]
    assert [p.pk for p in search_products(persian, brand=alias)] == [catalog[slug].pk]


@pytest.mark.parametrize(
    "query,slug",
    [
        ("اچ پی ویکتوس 15", "laptop"),
        ("اپل واچ سری 11", "watch"),
        ("ps5", "console"),
        ("پلی استیشن ۵ اسلیم", "console"),
        ("کنون ای او اس 850d", "camera"),
        ("ایپد 10", "tablet"),
        ("تی پی لینک ax1500", "network"),
        ("بن کیو gw2480", "monitor"),
        ("کیو سی وای t13", "audio"),
    ],
)
def test_model_families_and_multiword_brands(catalog, query, slug):
    assert [p.pk for p in search_products(query)] == [catalog[slug].pk]


def test_family_search_preserves_generation_and_requested_edition(catalog):
    assert search_products("ps4") == []
    assert search_products("ps5 pro") == []
    assert search_products("victus 16") == []
    assert search_products("ipad 11") == []
    assert search_products("اچ پی ویکتوس 15", brand="asus") == []


def test_brand_filter_also_handles_persian_brand_stored_in_catalog(catalog):
    product = catalog["audio"]
    product.brand = "کیو سی وای"
    product.save(update_fields=["brand"])
    assert [p.pk for p in search_products("qcy t13", brand="qcy")] == [product.pk]


def test_ambiguous_family_names_do_not_force_the_wrong_category():
    for query in ("alpha", "tuf gaming", "rog", "switch"):
        assert "category" not in parse_query(query)
