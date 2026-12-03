from datetime import timedelta
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from catalog.models import (
    CatalogProduct,
    Category,
    InteractionEvent,
    MatchDecision,
    Offer,
    PriceRecord,
    Report,
    RetailerProductPage,
    RetailerVariant,
    ReviewTask,
    Source,
    Store,
)
from catalog.profiles import identity_key

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def explicit_demo_catalog(settings):
    # These UI fixtures deliberately exercise the labelled demonstration catalog.
    # Default live-mode isolation is covered separately in test_live_catalog.py.
    settings.CATALOG_DEMO_ENABLED = True


def test_only_unknown_registration_has_labelled_headline_and_catalog_price(client, market):
    offer = market["offer"]
    offer.registration = "unknown"
    offer.save()
    response = client.get(reverse("product", args=[market["product"].pk]))
    assert response.context["summary"]["min_price"] is None
    assert response.context["display_summary"]["min_price"] == offer.price_toman
    assert response.context["registration_unconfirmed"] is True
    html = response.content.decode()
    assert "قیمت موجود؛ رجیستری متفاوت یا اعلام‌نشده" in html
    assert "قیمت معتبر موجود نیست" not in html
    assert "۰ پیشنهاد معتبر" not in html
    category = client.get(reverse("category", args=["phone"]))
    item = list(category.context["page_obj"])[0]
    assert item.min_price == offer.price_toman and item.registration_unconfirmed
    # An explicit filter must never be silently broadened.
    explicit = client.get(
        reverse("product", args=[market["product"].pk]), {"registration": "registered"}
    )
    assert explicit.context["display_summary"]["min_price"] is None
    assert not explicit.context["registration_unconfirmed"]


def test_unavailable_catalog_items_follow_priced_products(client, market):
    product = market["product"]
    product.title = "ZZZ available"
    product.save()
    unavailable = CatalogProduct.objects.create(
        category=product.category,
        title="AAA unavailable",
        brand="nova",
        model="missing",
        attributes=product.attributes,
        identity_key="unavailable-product",
    )
    items = list(client.get(reverse("category", args=["phone"])).context["page_obj"])
    assert [p.pk for p in items] == [product.pk, unavailable.pk]


def test_marketplace_vendor_name_and_platform_are_displayed_separately(client, market):
    offer = market["offer"]
    offer.merchant_name = "فروشنده مستقل"
    offer.save()
    response = client.get(reverse("product", args=[market["product"].pk]))
    html = response.content.decode()
    assert "فروشنده مستقل" in html
    assert "عرضه در " + market["store"].name in html
    assert response.context["summary"]["site_count"] == 1
    data = client.get(reverse("api_product", args=[market["product"].pk])).json()
    assert data["offers"][0]["store"] == "فروشنده مستقل"
    assert data["offers"][0]["platform"] == market["store"].name


def test_unknown_registration_seller_is_visible_without_lowering_comparable_price(client, market):
    other = Store.objects.create(name="فروشگاه دوم", slug="second")
    offer = market["offer"]
    offer.pk = None
    offer.seller = other
    offer.registration = "unknown"
    offer.price_toman = 10000000
    offer.save()
    response = client.get(reverse("product", args=[market["product"].pk]))
    assert response.context["summary"]["min_price"] == 20000000
    assert response.context["summary"]["store_count"] == 1
    assert list(response.context["other_registration_offers"]) == [offer]
    assert "فروشگاه دوم" in response.content.decode()
    category = client.get(reverse("category", args=["phone"]))
    assert "از ۲ فروشنده" in category.content.decode()
    assert f'href="/product/{market["product"].pk}/"' in category.content.decode()
    all_offers = client.get(
        reverse("product", args=[market["product"].pk]), {"registration": "any"}
    )
    assert all_offers.context["summary"]["store_count"] == 2
    assert not all_offers.context["other_registration_offers"]


def test_product_displays_unspecified_condition_as_new_without_status_label(client, market):
    other_store = Store.objects.create(name="فروشگاه دوم", slug="second")
    Offer.objects.create(
        variant=market["variant"],
        seller=other_store,
        price_toman=10000000,
        condition="unknown",
        registration="registered",
    )
    path = reverse("product", args=[market["product"].pk])
    response = client.get(path)
    html = BeautifulSoup(response.content, "html.parser")
    assert response.context["display_summary"]["min_price"] == 10000000
    assert "فروشنده" not in html.select_one(".item-overview-price").get_text()
    assert "۲ فروشنده از ۲ سایت" in html.select_one("#offers .item-section-heading").get_text()
    assert len(html.select("#offers .seller-offer-name")) == 2
    assert html.select_one('#offers a[href="/store/second/"]')
    assert not html.select(".offer-condition, .offer-conditions")

    filtered = client.get(path, {"condition": "new"})
    assert "۲ فروشنده از ۲ سایت" in filtered.content.decode()
    assert "/store/second/" in filtered.content.decode()
    assert "وضعیت کالا: نامشخص" not in filtered.content.decode()


def test_discovered_store_with_incomplete_products_is_visible(client, market):
    variant = market["variant"]
    variant.product = None
    variant.status = "review"
    variant.save()
    response = client.get(reverse("category", args=["phone"]))
    assert market["store"] in response.context["category_stores"]
    response = client.get(reverse("store", args=[market["store"].slug]))
    assert list(response.context["page_obj"]) == [market["offer"]]
    assert market["variant"].title in response.content.decode()
    assert len(BeautifulSoup(response.content, "html.parser").select("article.product-card")) == 1


@pytest.mark.parametrize("route", ["home", "search", "product"])
def test_source_product_photo_is_rendered_on_catalog_and_detail(client, market, route):
    product = market["product"]
    product.image_url = "https://images.example.test/product.png?size=600&view=front"
    product.save(update_fields=["image_url"])
    url = reverse(route, args=[product.pk]) if route == "product" else reverse(route)
    response = client.get(url)
    assert response.status_code == 200
    html = response.content.decode()
    assert 'class="product-photo"' in html
    assert 'src="https://images.example.test/product.png?size=600&amp;view=front"' in html
    assert 'referrerpolicy="no-referrer"' in html


@pytest.mark.parametrize(
    "photo", ["", "javascript:alert(1)", "https://user:secret@example.test/a.png"]
)
def test_missing_or_unsafe_photo_uses_category_visual(client, market, photo):
    product = market["product"]
    product.image_url = photo
    product.save(update_fields=["image_url"])
    html = client.get(reverse("product", args=[product.pk])).content.decode()
    assert 'class="product-photo"' not in html
    assert 'class="product-render"' in html


@pytest.fixture
def market():
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="فروشگاه نمونه", slug="sample-store", is_demo=True)
    source = Source.objects.create(store=store, key="sample", adapter="import")
    attrs = {"storage_gb": 256, "ram_gb": 8, "network": "5g", "package": "standard"}
    product = CatalogProduct.objects.create(
        category=category,
        title="گوشی NOVA مدل P1",
        brand="NOVA",
        model="P1",
        attributes=attrs,
        identity_key=identity_key("phone", "NOVA", "P1", attrs),
        is_demo=True,
    )
    page = RetailerProductPage.objects.create(
        source=source, external_id="page1", url="https://store.example/p1"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        external_id="variant1",
        category=category,
        title=product.title,
        brand=product.brand,
        model=product.model,
        attributes=attrs,
        identity_hash=product.identity_key,
        product=product,
        status="matched",
    )
    offer = Offer.objects.create(
        variant=variant,
        seller=store,
        price_toman=20_000_000,
        color="مشکی",
        registration="registered",
        warranty="۱۸ ماه",
    )
    PriceRecord.objects.create(
        offer=offer,
        price_toman=21_000_000,
        availability="in_stock",
        conditions={"registration": "registered", "condition": "new", "price_kind": "cash"},
        event_key="first",
        observed_at=timezone.now() - timedelta(days=1),
    )
    PriceRecord.objects.create(
        offer=offer,
        price_toman=20_000_000,
        availability="in_stock",
        conditions={"registration": "registered", "condition": "new", "price_kind": "cash"},
        event_key="second",
    )
    return {
        "category": category,
        "store": store,
        "source": source,
        "product": product,
        "variant": variant,
        "offer": offer,
    }


def sibling(market, *, category=None, model="P2", price=25_000_000):
    attrs = dict(market["product"].attributes)
    product = CatalogProduct.objects.create(
        category=category or market["category"],
        title=f"گوشی NOVA مدل {model}",
        brand="NOVA",
        model=model,
        attributes=attrs,
        identity_key=f"test-{model}",
        is_demo=True,
    )
    page = RetailerProductPage.objects.create(
        source=market["source"], external_id=model, url=f"https://store.example/{model}"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        external_id=model,
        category=product.category,
        title=product.title,
        brand=product.brand,
        model=model,
        attributes=attrs,
        identity_hash=product.identity_key,
        product=product,
        status="matched",
    )
    Offer.objects.create(
        variant=variant, seller=market["store"], price_toman=price, registration="registered"
    )
    return product


@pytest.fixture
def staff(client):
    user = get_user_model().objects.create_user(
        "staff", password="a-good-test-password", is_staff=True
    )
    client.force_login(user)
    return user


@pytest.mark.parametrize("route", ["home", "search", "compare", "login"])
def test_public_shell_is_persian_rtl(client, market, route):
    response = client.get(reverse(route))
    assert response.status_code == 200
    assert b'lang="fa" dir="rtl"' in response.content


def test_product_shows_actual_offer_history_and_demo_label(client, market):
    response = client.get(reverse("product", args=[market["product"].pk]))
    assert response.status_code == 200
    assert response.context["summary"]["min_price"] == 20_000_000
    assert len(response.context["history"]) == 2
    assert "داده نمونه" in response.content.decode()
    assert response.context["chart"]["min"] == 20_000_000


def test_offer_filters_exclude_wrong_color_and_condition(client, market):
    response = client.get(reverse("product", args=[market["product"].pk]), {"color": "سفید"})
    assert response.context["summary"]["offer_count"] == 0
    response = client.get(reverse("product", args=[market["product"].pk]), {"condition": "used"})
    assert response.context["summary"]["offer_count"] == 0
    response = client.get(reverse("product", args=[market["product"].pk]), {"condition": "invalid"})
    assert response.status_code == 400


def test_search_price_sort_filter_and_invalid_range(client, market):
    product2 = sibling(market)
    response = client.get(
        reverse("search"), {"category": "phone", "min_price": 22_000_000, "sort": "price_desc"}
    )
    assert [p.pk for p in response.context["page_obj"]] == [product2.pk]
    response = client.get(reverse("search"), {"min_price": 30, "max_price": 10})
    assert response.status_code == 400
    assert response.context["form"].errors


@pytest.mark.parametrize("brand", ["ASUS", "asus", "ایسوس"])
def test_brand_filter_renders_one_selected_option_for_aliases(client, market, brand):
    product = market["product"]
    product.brand = "ASUS"
    product.save(update_fields=["brand"])
    sibling(market)

    response = client.get(reverse("category", args=["phone"]), {"brand": brand})

    assert response.status_code == 200
    assert [item.pk for item in response.context["page_obj"]] == [product.pk]
    html = BeautifulSoup(response.content, "html.parser")
    options = html.select('input[type="radio"][name="brand"]')
    assert [option["value"] for option in options if option.has_attr("checked")] == ["ASUS"]
    assert sorted(option["value"] for option in options) == ["", "ASUS", "NOVA"]


def test_brand_filter_preserves_unknown_selection_and_omits_empty_brands(client, market):
    product = sibling(market)
    product.brand = ""
    product.save(update_fields=["brand"])
    unknown = 'Missing & "Brand"'

    response = client.get(reverse("category", args=["phone"]), {"brand": f"  {unknown}  "})

    assert response.status_code == 200
    assert response.context["result_count"] == 0
    html = BeautifulSoup(response.content, "html.parser")
    options = html.select('input[type="radio"][name="brand"]')
    assert [option["value"] for option in options if option.has_attr("checked")] == [unknown]
    assert sum(option["value"] == "" for option in options) == 1
    assert {option["value"] for option in options} == {"", "NOVA", unknown}


def test_technical_search_filters_and_validation(client, market):
    response = client.get(reverse("api_search"), {"ram_gb": 8, "storage_gb": 256})
    assert response.json()["count"] == 1
    assert client.get(reverse("api_search"), {"storage_gb": 512}).json()["count"] == 0
    assert client.get(reverse("api_search"), {"ram_gb": "not-a-number"}).status_code == 400
    response = client.get(reverse("api_product", args=[market["product"].pk]), {"color": "سفید"})
    assert response.json()["offers"] == []
    assert response.json()["min_price"] is None
    assert (
        client.get(
            reverse("api_product", args=[market["product"].pk]), {"condition": "bad"}
        ).status_code
        == 400
    )


def test_category_page_limits_category_and_paginates(client, market):
    for index in range(13):
        sibling(market, model=f"P{index + 2}")
    other_category = Category.objects.create(slug="laptop", name="لپ‌تاپ")
    sibling(market, category=other_category, model="L1")
    response = client.get(reverse("category", args=["phone"]), {"page": 2})
    assert response.status_code == 200
    assert response.context["result_count"] == 14
    assert len(response.context["page_obj"]) == 2
    assert all(p.category_id == market["category"].pk for p in response.context["page_obj"])


def test_compare_validates_category_count_and_missing_ids(client, market):
    product2 = sibling(market)
    market["product"].image_url = "https://images.example.test/first-watch.png"
    market["product"].save(update_fields=["image_url"])
    product2.image_url = "https://images.example.test/second-watch.png"
    product2.save(update_fields=["image_url"])
    response = client.get(reverse("compare"), {"ids": f"{market['product'].pk},{product2.pk}"})
    assert response.status_code == 200
    assert len(response.context["products"]) == 2
    assert f'src="{market["product"].image_url}"' in response.content.decode()
    assert f'src="{product2.image_url}"' in response.content.decode()
    other_category = Category.objects.create(slug="laptop", name="لپ‌تاپ")
    other = sibling(market, category=other_category, model="L1")
    for ids in [
        f"{market['product'].pk},{other.pk}",
        "1,2,3,4,5",
        "1,invalid",
        "1,999999",
        str(market["product"].pk),
    ]:
        assert client.get(reverse("compare"), {"ids": ids}).status_code == 400


def test_compare_question_limits_rows_and_preserves_full_comparison(client, market, monkeypatch):
    from unittest.mock import Mock

    first = market["product"]
    second = sibling(market)
    for product, ram in ((first, 8), (second, 12)):
        product.attributes = {"ram_gb": ram, "storage_gb": 256, "part_number": "private"}
        product.save(update_fields=["attributes"])
    second.attributes.pop("ram_gb")
    second.save(update_fields=["attributes"])
    ids = f"{first.pk},{second.pk}"
    interpret = Mock(return_value={"fields": ["ram_gb"], "missing_requested": True})
    monkeypatch.setattr("web.views.interpret_comparison", interpret)
    full = client.get(reverse("compare"), {"ids": ids})
    assert full.status_code == 200
    assert {"price", "store_count", "brand", "model", "ram_gb", "storage_gb"} <= {
        row["key"] for row in full.context["rows"]
    }
    interpret.assert_not_called()
    focused = client.get(reverse("compare"), {"ids": ids, "question": "رم ها و کیفیت دوربین"})
    assert focused.status_code == 200
    assert [row["key"] for row in focused.context["rows"]] == ["ram_gb"]
    assert focused.context["rows"][0]["values"] == [8, None]
    assert focused.context["missing_requested"]
    html = focused.content.decode()
    assert 'data-comparison-field="ram_gb"' in html
    assert 'data-comparison-field="price"' not in html
    assert 'data-comparison-field="storage_gb"' not in html
    assert "ثبت نشده" in html
    assert "مقایسهٔ کامل" in html
    fields = interpret.call_args.args[2]
    assert fields["ram_gb"]["recorded_for"] == 1
    assert "part_number" not in fields
    assert "main_camera_mp" not in fields
    interpret.assert_called_once()
    interpret.return_value = {}
    unavailable = client.get(reverse("compare"), {"ids": ids, "question": "فقط رم"})
    assert unavailable.context["rows"] == []
    assert unavailable.context["question_status"] == "unavailable"
    assert "نمایش مقایسهٔ کامل" in unavailable.content.decode()


def test_report_post_validates_target_and_message(client, market):
    endpoint = reverse("report")
    assert client.get(endpoint).status_code == 405
    assert client.post(endpoint, {"kind": "wrong_price", "message": "شرح مشکل"}).status_code == 400
    assert Report.objects.count() == 0
    response = client.post(
        endpoint,
        {
            "product": market["product"].pk,
            "kind": "wrong_price",
            "message": "قیمت فروشگاه تغییر کرده است.",
        },
    )
    assert response.status_code == 302
    report = Report.objects.get()
    assert report.product == market["product"]
    assert report.status == "new"


def test_report_csrf_enforced(market):
    client = Client(enforce_csrf_checks=True)
    assert (
        client.post(
            reverse("report"),
            {"product": market["product"].pk, "kind": "wrong_price", "message": "قیمت اشتباه است"},
        ).status_code
        == 403
    )


def test_staff_operations_requires_staff_not_only_login(client, market):
    assert client.get(reverse("operations")).status_code == 302
    user = get_user_model().objects.create_user("regular")
    client.force_login(user)
    assert client.get(reverse("operations")).status_code == 403
    task = ReviewTask.objects.create(
        variant=market["variant"], reason="review", suggested_product=market["product"]
    )
    assert (
        client.post(
            reverse("review_action", args=[task.pk]),
            {"action": "approve", "product": market["product"].pk},
        ).status_code
        == 403
    )
    assert MatchDecision.objects.count() == 0


def test_staff_operations_and_review_decision_use_real_service(client, staff, market):
    variant = market["variant"]
    variant.product = None
    variant.status = "review"
    variant.save()
    task = ReviewTask.objects.create(
        variant=variant, reason="review", suggested_product=market["product"]
    )
    assert client.get(reverse("operations")).status_code == 200
    endpoint = reverse("review_action", args=[task.pk])
    assert client.get(endpoint).status_code == 405
    detail = client.get(
        reverse("review_detail", args=[task.pk]), {"candidate": market["product"].pk}
    )
    response = client.post(
        endpoint,
        {
            **detail.context["decision_form"].initial,
            "action": "approve",
            "reason": "مشخصات و مدل یکسان است.",
            "evidence_reference": "شاهد مصنوعی آزمون مرور رابط",
        },
    )
    assert response.status_code == 302
    variant.refresh_from_db()
    task.refresh_from_db()
    assert variant.product_id == market["product"].pk
    assert variant.human_verified
    assert task.status != "pending"
    decision = variant.decisions.latest("pk")
    assert decision.actor == staff
    undo = client.get(reverse("decision_detail", args=[decision.pk]))
    assert (
        client.post(
            reverse("undo_match", args=[decision.pk]),
            {
                "token": undo.context["undo_form"].initial["token"],
                "reason": "بازگردانی تصمیم برای بررسی دوباره",
            },
        ).status_code
        == 302
    )
    variant.refresh_from_db()
    assert variant.product_id is None


def test_staff_rejects_conflicting_product_without_overriding_identity(client, staff, market):
    wrong_product = sibling(market)
    task = ReviewTask.objects.create(
        variant=market["variant"], reason="review", suggested_product=wrong_product
    )
    detail = client.get(reverse("review_detail", args=[task.pk]), {"candidate": wrong_product.pk})
    response = client.post(
        reverse("review_action", args=[task.pk]),
        {
            **detail.context["decision_form"].initial,
            "action": "approve",
            "reason": "بررسی تطبیق با محصول پیشنهادی",
            "evidence_reference": "دادهٔ مصنوعی مشخصات آزمون",
        },
        follow=True,
    )
    assert response.status_code == 400
    market["variant"].refresh_from_db()
    task.refresh_from_db()
    assert market["variant"].product_id == market["product"].pk
    assert task.status == "pending"
    assert "ثبت تصمیم انجام نشد" in response.content.decode()


def test_staff_report_resolution_is_post_and_validated(client, staff, market):
    report = Report.objects.create(
        product=market["product"], kind="wrong_price", message="اشکال قیمت"
    )
    endpoint = reverse("resolve_report", args=[report.pk])
    assert client.get(endpoint).status_code == 405
    assert client.post(endpoint, {"resolution": "x"}).status_code == 400
    assert (
        client.post(
            endpoint, {"resolution": "اطلاعات بررسی و اصلاح شد", "status": "resolved"}
        ).status_code
        == 302
    )
    report.refresh_from_db()
    assert report.status == "resolved"
    assert report.resolved_at


def test_demo_offer_stays_local(client, market):
    response = client.post(reverse("visit_offer", args=[market["offer"].pk]))
    assert response.status_code == 302
    assert response.url == reverse("offer", args=[market["offer"].pk])
    detail = client.get(response.url)
    assert detail.status_code == 200
    assert "دادهٔ آزمایشی" in detail.content.decode()
    assert b'href="https://store.example/p1"' not in detail.content


def test_json_endpoints_and_health(client, market):
    response = client.get(reverse("api_search"), {"q": "NOVA", "mode": "vector"})
    assert response.status_code == 200
    assert response.json()["results"][0]["is_demo"] is True
    product = client.get(reverse("api_product", args=[market["product"].pk])).json()
    assert product["offers"][0]["price"] == 20_000_000
    assert product["attributes"]["storage_gb"] == 256
    history = client.get(reverse("api_history", args=[market["product"].pk])).json()
    assert len(history["history"]) == 2
    assert history["currency"] == "IRT"
    assert client.get(reverse("health")).json()["status"] == "ok"
    assert client.get(reverse("api_search"), {"mode": "unsupported"}).status_code == 400
    assert client.post(reverse("api_search")).status_code == 405


def test_inactive_product_is_hidden_from_public_and_api(client, market):
    product = market["product"]
    product.is_active = False
    product.save()
    assert client.get(reverse("product", args=[product.pk])).status_code == 404
    assert client.get(reverse("api_product", args=[product.pk])).status_code == 404
    assert client.get(reverse("api_search")).json()["count"] == 0


def test_public_catalog_hides_unpriced_products_and_internal_identifiers(client, market, settings):
    settings.CATALOG_HIDE_UNPRICED = True
    settings.CATALOG_PUBLIC_CACHE_SECONDS = 0
    product = market["product"]
    product.attributes = {**product.attributes, "part_number": "INTERNAL-123", "gtin": "12345678"}
    product.save(update_fields=["attributes"])
    empty = CatalogProduct.objects.create(
        category=product.category,
        title="Unpriced test item",
        brand="test",
        model="unpriced",
        identity_key="unpriced-test",
    )
    response = client.get(reverse("product", args=[product.pk]))
    assert response.status_code == 200
    assert "INTERNAL-123" not in response.content.decode()
    assert "شماره قطعه سازنده" not in response.content.decode()
    assert client.get(reverse("product", args=[empty.pk])).status_code == 404
    assert client.get(reverse("api_product", args=[empty.pk])).status_code == 404
    category = client.get(reverse("category", args=[product.category.slug]))
    assert category.context["result_count"] == 1
    assert "Unpriced test item" not in category.content.decode()
    assert (
        client.get(reverse("api_search"), {"category": product.category.slug}).json()["count"] == 1
    )


def test_non_apple_registration_default_preserves_recorded_evidence(client, market, settings):
    settings.CATALOG_NON_APPLE_REGISTRY_DEFAULT = True
    offer = market["offer"]
    variant = offer.variant
    variant.brand = "samsung"
    variant.model = "galaxy a56"
    variant.save(update_fields=["brand", "model"])
    offer.registration = "unknown"
    offer.save(update_fields=["registration"])
    assert offer.public_registration == "registered" and offer.registration_assumed
    response = client.get(reverse("offer", args=[offer.pk]))
    assert "رجیسترشده" in response.content.decode()
    assert "رجیسترشده (پیش‌فرض)" not in response.content.decode()
    from catalog.registration import public_registration_filter

    assert Offer.objects.filter(public_registration_filter("registered"), pk=offer.pk).exists()
    offer.refresh_from_db()
    assert offer.registration == "unknown"
    variant.brand = "apple"
    variant.model = "iphone 17"
    variant.save(update_fields=["brand", "model"])
    offer.refresh_from_db()
    assert offer.public_registration == "unknown" and not offer.registration_assumed
    assert not Offer.objects.filter(public_registration_filter("registered"), pk=offer.pk).exists()


def test_history_handles_single_flat_and_empty_series():
    from web.views import history_chart

    assert history_chart([]) is None
    one = history_chart([{"day": "2026-01-01", "price": 100}])
    assert one["count"] == 1
    assert "nan" not in one["points"]
    flat = history_chart([{"day": "2026-01-01", "price": 100}, {"day": "2026-01-02", "price": 100}])
    assert flat["min"] == flat["max"] == 100


def test_database_health_does_not_expose_exception(client):
    with patch("web.views.connection.cursor", side_effect=RuntimeError("private detail")):
        response = client.get(reverse("health"))
    assert response.status_code == 503
    assert "private detail" not in response.content.decode()


def test_boolean_specs_render_as_persian_text_and_keep_api_types(client, market):
    product = market["product"]
    product.attributes = {**product.attributes, "anc": False}
    product.save(update_fields=["attributes"])
    response = client.get(reverse("product", args=[product.pk]))
    assert "ندارد" in response.content.decode()
    assert ">False<" not in response.content.decode()
    data = client.get(reverse("api_product", args=[product.pk])).json()
    assert data["attributes"]["anc"] is False
    product.attributes["anc"] = True
    product.save(update_fields=["attributes"])
    response = client.get(reverse("product", args=[product.pk]))
    assert ">دارد<" in response.content.decode()


def test_popularity_sort_is_exposed_and_uses_recent_interactions(client, market):
    popular = sibling(market)
    InteractionEvent.objects.create(
        product=popular, kind="view", session_hash="recent", day=timezone.localdate()
    )
    InteractionEvent.objects.create(
        product=market["product"],
        kind="view",
        session_hash="old",
        day=timezone.localdate() - timedelta(days=60),
    )
    response = client.get(reverse("search"), {"category": "phone", "sort": "popular"})
    assert response.status_code == 200
    assert response.context["page_obj"].object_list[0].pk == popular.pk
    assert 'value="popular"' in response.content.decode()
    assert (
        client.get(reverse("api_search"), {"sort": "popular"}).json()["results"][0]["id"]
        == popular.pk
    )


def test_staff_mutations_require_csrf_even_for_authenticated_staff(staff, market):
    protected = Client(enforce_csrf_checks=True)
    protected.force_login(staff)
    endpoints = [
        reverse("review_action", args=[1]),
        reverse("undo_match", args=[1]),
        reverse("merge"),
        reverse("resolve_report", args=[1]),
    ]
    for endpoint in endpoints:
        assert protected.get(endpoint).status_code == 405
        assert protected.post(endpoint, {}).status_code == 403
    assert MatchDecision.objects.count() == 0


@pytest.mark.parametrize(
    "bad_url",
    [
        "javascript:alert(1)",
        "data:text/html,hello",
        "//store.example/p1",
        "https://[broken/p1",
        "https://store.example:invalid/p1",
        "https://store.example:0/p1",
        "https://user:password@store.example/p1",
        "https://store.example\\@other.example/p1",
        "https://store.example/\nnext",
        "https://other.example/p1",
        "http://store.example/p1",
        "https://store.example:8443/p1",
    ],
)
def test_bad_outbound_url_never_redirects_or_records_click(client, market, bad_url):
    product = market["product"]
    product.is_demo = False
    product.save(update_fields=["is_demo"])
    store = market["store"]
    store.is_demo = False
    store.save(update_fields=["is_demo"])
    source = market["source"]
    source.base_url = "https://store.example/"
    source.save(update_fields=["base_url"])
    page = market["variant"].page
    page.url = bad_url
    page.save(update_fields=["url"])
    response = client.post(reverse("visit_offer", args=[market["offer"].pk]))
    assert response.status_code == 404
    assert not InteractionEvent.objects.filter(kind="click").exists()


def test_valid_outbound_click_is_deduplicated_and_get_is_disallowed(client, market):
    product = market["product"]
    product.is_demo = False
    product.save(update_fields=["is_demo"])
    store = market["store"]
    store.is_demo = False
    store.save(update_fields=["is_demo"])
    source = market["source"]
    source.base_url = "https://store.example/"
    source.save(update_fields=["base_url"])
    endpoint = reverse("visit_offer", args=[market["offer"].pk])
    assert client.get(endpoint).status_code == 405
    for _ in range(2):
        response = client.post(endpoint)
        assert response.status_code == 302
        assert response.url == "https://store.example/p1"
    assert InteractionEvent.objects.filter(product=product, kind="click").count() == 1


@pytest.mark.parametrize(
    "registration,available,amount,expected_url",
    [
        ("", True, 20000000, "https://store.example/p1"),
        ("unknown", True, 10000000, "https://other.example/same-product"),
        ("", False, 10000000, "https://other.example/same-product"),
    ],
)
def test_source_link_belongs_to_the_displayed_price_and_registration(
    client, market, registration, available, amount, expected_url
):
    product, store, source = market["product"], market["store"], market["source"]
    product.is_demo = store.is_demo = False
    product.save()
    store.save()
    source.base_url = "https://store.example"
    source.save()
    if not available:
        market["offer"].availability = "out_of_stock"
        market["offer"].save()
    other = Store.objects.create(name="Other merchant", slug="other")
    other_source = Source.objects.create(store=other, key="other", base_url="https://other.example")
    page = RetailerProductPage.objects.create(
        source=other_source, external_id="other", url="https://other.example/same-product"
    )
    variant = RetailerVariant.objects.create(
        page=page,
        external_id="other",
        category=product.category,
        product=product,
        title=product.title,
        model=product.model,
        brand=product.brand,
        attributes=product.attributes,
        identity_hash=product.identity_key,
        status="matched",
    )
    Offer.objects.create(
        variant=variant,
        seller=other,
        price_toman=10000000,
        registration="unknown",
        color="white",
    )
    filters = {"registration": registration}
    response = client.get(reverse("category", args=["phone"]), filters)
    item = list(response.context["page_obj"])[0]
    # Categories use the default comparison policy; registration is a detail-page filter.
    category_url = "https://store.example/p1" if available else "https://other.example/same-product"
    assert item.min_price == (20000000 if available else 10000000)
    assert item.price_source["url"] == category_url
    assert f'href="{category_url}"' not in response.content.decode()
    detail = client.get(reverse("product", args=[product.pk]), filters)
    assert detail.context["price_source"]["url"] == expected_url
    assert detail.context["display_summary"]["min_price"] == amount


def test_unavailable_product_shows_observed_price_and_source_without_comparison_claim(
    client, market
):
    market["product"].is_demo = market["store"].is_demo = False
    market["product"].save()
    market["store"].save()
    market["source"].base_url = "https://store.example"
    market["source"].save()
    market["offer"].availability = "out_of_stock"
    market["offer"].save()
    response = client.get(reverse("category", args=["phone"]))
    item = list(response.context["page_obj"])[0]
    assert item.min_price is None and item.store_count == 0
    assert item.display_price == market["offer"].price_toman and item.price_is_observed
    assert item.display_offer.availability == "out_of_stock"
    assert item.price_source["url"] == "https://store.example/p1"
    assert item.price_source["checked_at"] == market["offer"].last_seen_at
    html = BeautifulSoup(response.content, "html.parser")
    card = html.select_one(".compact-card")
    assert card.select_one(".card-seller-count").get_text(strip=True) == "از ۱ فروشنده"
    assert not card.select_one(".observed-price-status")
    assert not card.select_one(".compact-card-meta a")
    assert "منبع قیمت" not in card.get_text()
    assert 'href="https://store.example/p1"' not in str(card)


def test_source_link_never_exposes_an_unrelated_origin(client, market):
    market["product"].is_demo = market["store"].is_demo = False
    market["product"].save()
    market["store"].save()
    market["source"].base_url = "https://different.example"
    market["source"].save()
    response = client.get(reverse("category", args=["phone"]))
    item = list(response.context["page_obj"])[0]
    assert item.price_source is None
    assert 'href="https://store.example/p1"' not in response.content.decode()
    api = client.get(reverse("api_product", args=[market["product"].pk])).json()
    assert api["offers"][0]["source_url"] == ""


def test_invalid_product_filter_does_not_record_a_view(client, market):
    endpoint = reverse("product", args=[market["product"].pk])
    assert client.get(endpoint, {"condition": "invalid"}).status_code == 400
    assert InteractionEvent.objects.count() == 0
    assert client.get(endpoint).status_code == 200
    assert client.get(endpoint).status_code == 200
    assert InteractionEvent.objects.filter(kind="view").count() == 1


def test_history_api_validates_offer_filters_and_uses_historical_conditions(client, market):
    offer = market["offer"]
    PriceRecord.objects.create(
        offer=offer,
        price_toman=15_000_000,
        availability="in_stock",
        conditions={
            "registration": "registered",
            "condition": "used",
            "price_kind": "cash",
            "color": "سفید",
        },
        event_key="used-white",
        observed_at=timezone.now() - timedelta(days=2),
    )
    endpoint = reverse("api_history", args=[market["product"].pk])
    response = client.get(endpoint, {"condition": "used", "color": "سفید"})
    assert response.status_code == 200
    assert [row["price"] for row in response.json()["history"]] == [15_000_000]
    assert client.get(endpoint, {"condition": "used", "color": "مشکی"}).json()["history"] == []
    assert client.get(endpoint, {"condition": "not-valid"}).status_code == 400


def test_review_requires_explicit_product_even_when_suggestion_exists(client, staff, market):
    task = ReviewTask.objects.create(
        variant=market["variant"], suggested_product=market["product"], reason="needs_confirmation"
    )
    detail = client.get(reverse("review_detail", args=[task.pk]))
    for action in ("approve", "reject"):
        response = client.post(
            reverse("review_action", args=[task.pk]),
            {
                **detail.context["decision_form"].initial,
                "action": action,
                "product": "",
                "reason": "بررسی بدون انتخاب محصول پایه",
                "evidence_reference": "نمونهٔ مصنوعی آزمون انتخاب",
            },
            follow=True,
        )
        assert response.status_code == 400
    assert not MatchDecision.objects.exists()
    task.refresh_from_db()
    assert task.status == "pending"


def test_login_does_not_follow_external_next_parameter(client):
    user = get_user_model().objects.create_user(
        "redirect-test", password="good-test-password", is_staff=True
    )
    response = client.post(
        reverse("login") + "?next=https://other.example/",
        {
            "username": user.username,
            "password": "good-test-password",
            "next": "https://other.example/",
        },
    )
    assert response.status_code == 302
    assert response.url == reverse("operations")


def test_external_link_filter_does_not_mark_unsafe_urls_as_links():
    from django.template import Context, Template

    template = Template("{% load market %}{{ value|safe_http_url }}")
    for value in (
        "javascript:alert(1)",
        "https://[bad",
        "https://user@store.example",
        "https://store.example\\other",
        "https://store.example/\rnext",
    ):
        assert template.render(Context({"value": value})) == ""
    assert (
        template.render(Context({"value": "https://store.example/a?q=1&b=2"}))
        == "https://store.example/a?q=1&amp;b=2"
    )


def test_home_features_one_product_per_nonempty_category_in_category_order(client, market):
    phone = market["category"]
    phone.order = 2
    phone.save(update_fields=["order"])
    popular_phone = sibling(market)
    sibling(market, model="P3")
    laptop_category = Category.objects.create(slug="laptop", name="لپ‌تاپ", order=1)
    laptop = sibling(market, category=laptop_category, model="L1")
    Category.objects.create(slug="camera", name="دوربین", order=0)
    InteractionEvent.objects.create(product=popular_phone, kind="view", session_hash="featured")
    response = client.get(reverse("home"))
    assert response.status_code == 200
    featured = response.context["products"]
    assert [product.pk for product in featured] == [laptop.pk, popular_phone.pk]
    assert len({product.category_id for product in featured}) == len(featured)


def test_home_uses_real_unmatched_category_cards_and_omits_global_stats(client, market):
    category = Category.objects.create(slug="monitor", name="مانیتور", order=4)
    page = RetailerProductPage.objects.create(
        source=market["offer"].variant.page.source,
        external_id="home-monitor",
        url="https://shop.example/home-monitor",
    )
    variant = RetailerVariant.objects.create(
        page=page, category=category, external_id="home-monitor",
        title="مانیتور نمونه واقعی", brand="example", model="sample",
        identity_hash="home-monitor",
    )
    offer = Offer.objects.create(
        variant=variant, seller=market["store"], price_toman=12_000_000
    )
    response = client.get(reverse("home"))
    assert response.status_code == 200
    html = response.content.decode()
    assert "محصول تأییدشده" not in html
    assert not BeautifulSoup(html, "html.parser").select(".hero-footnote")
    assert "product_count" not in response.context
    assert "store_count" not in response.context
    assert any(entry.get("offer") == offer for entry in response.context["home_featured_items"])
    assert reverse("offer", args=[offer.pk]) in html
    assert not CatalogProduct.objects.filter(category=category).exists()
    soup = BeautifulSoup(html, "html.parser")
    form = soup.select_one(".home-search-form")
    assert form["action"] == reverse("search")
    assert form.select_one('select[name="category"] option[value="monitor"]')
    assert form.select_one('input[name="q"]')
    assert form.select_one(".home-category-select-wrap .home-chevron")
    assert all(
        card.select_one(".home-category-label > strong")
        and not card.select_one(".home-arrow")
        for card in soup.select(".home-category-card")
    )
    assert soup.select_one("[data-home-product-rail]")


def test_signed_in_home_reuses_prepared_featured_cards(
    client, market, settings, django_user_model, monkeypatch
):
    from web import views
    from web.browse_cache import _browse_cache, warm_public_home_once

    settings.CATALOG_PUBLIC_CACHE_SECONDS = 30
    _browse_cache.clear()
    try:
        url = reverse("product", args=[market["product"].pk])
        first = warm_public_home_once("testserver", secure=False)
        assert url in first.content.decode()

        def unexpected_rebuild():
            pytest.fail("The featured catalog is already warmed")

        monkeypatch.setattr(views, "_build_home_catalog_context", unexpected_rebuild)
        client.force_login(django_user_model.objects.create_user(username="featured-visitor"))
        response = client.get(reverse("home"))
        assert response.status_code == 200
        assert url in response.content.decode()
        assert "حساب من" in response.content.decode()
    finally:
        _browse_cache.clear()


def test_home_limits_price_verification_to_featured_candidates(client, market, monkeypatch):
    from web import views

    for index in range(12):
        popular = sibling(market, model=f"featured-{index}")
    InteractionEvent.objects.create(product=popular, kind="view", session_hash="featured")
    decorate = views.decorate
    attach_prices = views.attach_browse_prices
    checked = []
    decorated = []

    def track_prices(products, **kwargs):
        products = list(products)
        checked.extend(p.pk for p in products)
        return attach_prices(products, **kwargs)

    def track_display(products):
        products = list(products)
        decorated.extend(p.pk for p in products)
        return decorate(products)

    monkeypatch.setattr(views, "attach_browse_prices", track_prices)
    monkeypatch.setattr(views, "decorate", track_display)
    response = client.get(reverse("home"))
    assert response.status_code == 200
    assert checked == [popular.pk]
    assert decorated == [popular.pk]
    assert [p.pk for p in response.context["products"]] == [popular.pk]
    assert response.context["products"][0].display_price == 25_000_000


def test_home_checks_remaining_candidates_when_most_popular_has_no_price(client, market):
    popular = sibling(market, model="unpriced-popular", price=None)
    InteractionEvent.objects.create(product=popular, kind="view", session_hash="featured")
    response = client.get(reverse("home"))
    assert response.status_code == 200
    assert [p.pk for p in response.context["products"]] == [market["product"].pk]


def test_text_technical_filters_normalize_case_and_whitespace(client, market):
    category = Category.objects.create(slug="console", name="کنسول")
    console = sibling(market, category=category, model="C1")
    console.attributes = {"storage_gb": 512, "edition": "digital", "package": "standard"}
    console.save(update_fields=["attributes"])
    response = client.get(reverse("api_search"), {"category": "console", "edition": " Digital "})
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["results"]] == [console.pk]


def test_home_preserves_configured_order_across_all_categories(client, market, settings):
    from catalog.profiles import PROFILES

    # This fixture creates price-less demonstration products; test ordering
    # independently of the production watch price floor.
    settings.CATALOG_WATCH_MIN_PRICE_TOMAN = 0
    settings.CATALOG_CONSOLE_MIN_PRICE_TOMAN = 0
    settings.CATALOG_NETWORK_ENABLED = True
    settings.CATALOG_CAMERA_ENABLED = True
    expected = list(PROFILES)
    for index, slug in enumerate(expected):
        category, _ = Category.objects.update_or_create(
            slug=slug, defaults={"name": PROFILES[slug]["name"], "order": index}
        )
        if slug == "phone":
            continue
        CatalogProduct.objects.create(
            category=category,
            title=f"Featured {20 - index}",
            brand="DEMO",
            model=slug,
            attributes={"package": "standard"},
            identity_key=f"featured-{slug}",
            is_demo=True,
        )
    response = client.get(reverse("home"))
    assert [category.slug for category in response.context["categories"]] == expected
    assert [product.category.slug for product in response.context["products"]] == expected

def test_store_linked_offer_is_not_duplicated_by_canonical_product(client, market):
    other = Store.objects.create(name="Other", slug="other-listing")
    other_source = Source.objects.create(
        store=other, key="other-listing", base_url="https://other.example"
    )
    other_page = RetailerProductPage.objects.create(
        source=other_source, external_id="other", url="https://other.example/phone"
    )
    variant = market["variant"]
    other_variant = RetailerVariant.objects.create(
        page=other_page, external_id="other", category=variant.category,
        title=variant.title, brand=variant.brand, model=variant.model,
        attributes=variant.attributes, identity_hash="other-linked",
        product=market["product"],
    )
    Offer.objects.create(variant=other_variant, seller=other, price_toman=1)
    response = client.get(reverse("store", args=[market["store"].slug]))
    assert response.status_code == 200
    assert list(response.context["page_obj"]) == [market["offer"]]
    soup = BeautifulSoup(response.content, "html.parser")
    cards = soup.select("article.product-card")
    assert len(cards) == 1
    assert cards[0].select_one("h3 a")["href"] == reverse("offer", args=[market["offer"].pk])
