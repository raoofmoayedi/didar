import pytest
from django.urls import reverse

from catalog.models import BaseProduct, Category, Offer, ProductPage, Source, SourceVariant, Store
from catalog.services.search import parse_query, search_products
from catalog.services.search_aliases import normalize_search_text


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
            BaseProduct.objects.create(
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


@pytest.mark.django_db
def test_aliases_also_find_unlinked_merchant_offers(catalog):
    store = Store.objects.create(slug="alias-store", name="Shop")
    source = Source.objects.create(key="alias-store", store=store, base_url="https://shop.example")
    page = ProductPage.objects.create(
        source=source, external_id="13", url="https://shop.example/13"
    )
    variant = SourceVariant.objects.create(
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
