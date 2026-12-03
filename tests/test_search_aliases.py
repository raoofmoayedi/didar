import pytest
from django.core.cache import cache
from django.urls import reverse

from catalog.models import (
    CatalogProduct,
    Category,
    Offer,
    RetailerProductPage,
    RetailerVariant,
    Source,
    Store,
)
from catalog.services import query_intent
from catalog.services.search import parse_query, search_products
from catalog.services.search_aliases import normalize_search_text
from catalog.services.search_spelling import repair_spelling
from matching.llm import AdjudicationUnavailable


@pytest.mark.parametrize(
    "query,category",
    [
        ("tv", "television"),
        ("TV", "television"),
        ("تلوزیون", "television"),
        ("televizion", "television"),
        ("television", "television"),
        ("laptop", "laptop"),
        ("لپتاپ", "laptop"),
        ("gooshi", "phone"),
        ("goshi samsung", "phone"),
        ("tablet", "tablet"),
        ("headphone", "audio"),
        ("handsfree", "audio"),
        ("monitor", "monitor"),
        ("modem", "network"),
        ("smartwatch", "watch"),
        ("camera", "camera"),
        ("console", "console"),
    ],
)
def test_common_category_names(query, category):
    assert parse_query(query)["category"] == category


@pytest.mark.parametrize(
    "query", ["ایفون ۱۳", "ايفون ١٣", "aifon13", "ayfon 13", "ifon 13", "eyfon 13", "iPhOnE 13"]
)
def test_phone_spelling_normalizes_without_losing_generation(query):
    assert normalize_search_text(query) == "iphone 13"


@pytest.mark.parametrize("word", ["atv", "tvs", "smartvision", "microphone", "headphonejack"])
def test_aliases_do_not_rewrite_inside_unrelated_words(word):
    assert normalize_search_text(word) == word
    assert "category" not in parse_query(word)


@pytest.mark.parametrize(
    "query,inches",
    [
        ("تلوززون 32 اینع", 32),
        ("تلوززون ۳۲ اینچ", 32),
        ("تلویزیون ۳۲ اینع", 32),
        ("TV 32-inch", 32),
        ("تلویزیون ۳۱٫۵ اینچی", 31.5),
    ],
)
def test_display_query_recovers_spelling_and_reads_inches(query, inches):
    assert parse_query(query) == {"category": "television", "screen_inches": inches}


@pytest.mark.parametrize(
    "query", ["تلویزیون ۳۲ یا ۴۳ اینچ", "تلویزیون ۳۲ اینچ یا ۴۳", "آیفون ۱۷ اینه"]
)
def test_display_query_keeps_ambiguous_or_unrelated_numbers_out_of_screen_filter(query):
    assert "screen_inches" not in parse_query(query)


@pytest.fixture
def catalog(db):
    phone = Category.objects.create(slug="phone", name="موبایل")
    television = Category.objects.create(slug="television", name="تلویزیون")
    result = []
    for number, (category, model, brand) in enumerate(
        [
            (phone, "iphone 13", "apple"),
            (phone, "iphone 13 pro max", "apple"),
            (phone, "iphone 12", "apple"),
            (phone, "galaxy a57", "samsung"),
            (television, "c4", "lg"),
        ]
    ):
        result.append(
            CatalogProduct.objects.create(
                category=category,
                title=f"{brand} {model}",
                model=model,
                brand=brand,
                identity_key=f"aliases-{number}",
                attributes={},
            )
        )
    return result


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["lexical", "vector", "hybrid"])
def test_broad_family_and_exact_model_aliases_agree(catalog, mode):
    baseline = [p.pk for p in search_products("iphone", mode=mode)]
    assert baseline
    for alias in ("ایفون", "آیفون", "aifon", "ifon"):
        assert [p.pk for p in search_products(alias, mode=mode)] == baseline
        assert [p.pk for p in search_products(alias + " ۱۳", mode=mode)] == [catalog[0].pk]
    assert [p.pk for p in search_products("aifon13 promax", mode=mode)] == [catalog[1].pk]


@pytest.mark.django_db
@pytest.mark.parametrize("query", ["tv", "تلوزیون", "televizion", "television"])
def test_tv_aliases_filter_category_in_html_and_api(catalog, client, query):
    assert [p.pk for p in search_products(query)] == [catalog[-1].pk]
    page = client.get(reverse("search"), {"q": query})
    assert page.status_code == 200
    assert page.context["result_count"] == 1
    data = client.get(reverse("api_search"), {"q": query}).json()
    assert [p["id"] for p in data["results"]] == [catalog[-1].pk]


@pytest.mark.django_db
def test_category_brand_and_model_aliases_compose(catalog):
    assert [p.pk for p in search_products("goshi samsong A57")] == [catalog[3].pk]
    assert [p.pk for p in search_products("gooshi aifon13")] == [catalog[0].pk]
    assert search_products("aifon 14") == []
    assert search_products("tv", category="phone") == []
    assert parse_query("tv زیر ۳۰ میلیون") == {"category": "television", "max_price": 30_000_000}


def test_tv_typo_uses_screen_specs_in_web_and_merchant_results(catalog, client):
    tv = catalog[-1]
    tv.attributes = {"screen_inches": 32}
    tv.save(update_fields=["attributes"])
    CatalogProduct.objects.create(
        category=tv.category,
        title="تلویزیون 43 اینچ",
        model="43c",
        brand="lg",
        identity_key="other-screen",
        attributes={"screen_inches": 43},
    )
    store = Store.objects.create(slug="screen-store", name="Shop")
    source = Source.objects.create(key="screen-store", store=store, base_url="https://shop.example")
    for inches in (32, 43):
        page = RetailerProductPage.objects.create(
            source=source, external_id=str(inches), url=f"https://shop.example/{inches}"
        )
        variant = RetailerVariant.objects.create(
            page=page,
            category=tv.category,
            title=f"تلویزیون رده {inches}",
            identity_hash=f"screen-{inches}",
            attributes={"screen_inches": inches},
        )
        offer = Offer.objects.create(variant=variant, seller=store, price_toman=1_000_000)
        if inches == 32:
            wanted = offer.pk
    query = {"q": "تلوززون 32 اینع"}
    payload = client.get(reverse("api_search"), query).json()
    assert [row["id"] for row in payload["results"]] == [tv.pk]
    assert [row["id"] for row in payload["source_offers"]] == [wanted]
    assert payload["model_query"] is False
    response = client.get(reverse("search"), query)
    assert response.status_code == 200
    assert response.context["result_count"] == 1


def test_family_spelling_keeps_the_exact_model_and_capacity_when_the_llm_is_offline(
    catalog, client
):
    product = catalog[0]
    product.attributes = {"storage_gb": 256}
    product.save(update_fields=["attributes"])
    other = catalog[1]
    other.attributes = {"storage_gb": 256}
    other.save(update_fields=["attributes"])
    query = "ایفن ۱۳ ۲۵۶ گیگ"
    result = client.get(reverse("api_search"), {"q": query}).json()
    assert result["model_query"]
    assert [row["id"] for row in result["results"]] == [product.pk]


def test_llm_spelling_uses_catalog_choices_and_keeps_the_rest_of_the_query(
    catalog, settings, monkeypatch
):
    settings.SEARCH_LLM_ENABLED = True
    settings.LLM_PROVIDER = "ollama"
    settings.LLM_MODEL = "local-model"
    settings.LLM_BASE_URL = "http://127.0.0.1:11434"
    for product, brand in zip(catalog[:2], ("zoqaa", "zoqoa"), strict=True):
        product.brand = brand
        product.save(update_fields=["brand"])
    cache.delete(f"didar:spelling-words:{int(settings.CATALOG_DEMO_ENABLED)}:phone")
    asked = []

    def request(configuration, payload, system, validate, schema, **options):
        asked.append(payload)
        assert options["schema_name"] == "search_spelling"
        if payload["query"].endswith("؟"):
            try:
                return validate({"id": 99, "query": "other 999 512"}), 10
            except ValueError:
                raise AdjudicationUnavailable("invalid") from None
        id_for_brand = next(int(i) for i, text in payload["options"].items() if "zoqoa" in text)
        return validate({"id": id_for_brand}), 10

    monkeypatch.setattr(query_intent, "request_structured_json", request)
    query = "گوشی zoqea 17 256 گیگ زیر 90 میلیون"
    result, _ = repair_spelling(query, category="phone")
    assert result == query.replace("zoqea", "zoqoa")
    assert len(asked[0]["options"]) == 2
    assert repair_spelling(query + "؟", category="phone")[0] == query + "؟"
    assert repair_spelling("گوشی za330 256 گیگ", category="phone")[0] == "گوشی za330 256 گیگ"
    assert len(asked) == 2


@pytest.mark.django_db
def test_aliases_also_find_unlinked_merchant_offers(catalog):
    store = Store.objects.create(slug="alias-store", name="Shop")
    source = Source.objects.create(key="alias-store", store=store, base_url="https://shop.example")
    page = RetailerProductPage.objects.create(
        source=source, external_id="13", url="https://shop.example/13"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        external_id="13",
        category=catalog[0].category,
        title="گوشی ایفون ۱۳",
        model="",
        brand="",
        attributes={},
        identity_hash="alias-offer",
    )
    offer = Offer.objects.create(variant=variant, seller=store, price_toman=100_000_000)
    for query in ("aifon13", "ایفون ۱۳", "iphone 13", "gooshi ifon13"):
        assert [o.pk for o in search_products(query).source_offers] == [offer.pk]
