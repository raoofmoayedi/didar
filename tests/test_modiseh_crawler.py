import json

import pytest

from catalog.models import Category, Source
from ingestion.http import CrawlError
from ingestion.modiseh_crawler import ModisehCrawler
from ingestion.services import _prepare

URL = "https://www.modiseh.com/product/mp-fixture/"


def product_page(*, same_photo=False, conflicting_price=False, single_color=False):
    red = "https://cdn.modiseh.com/red.jpg"
    blue = red if same_photo else "https://cdn.modiseh.com/blue.jpg"
    options = [
        {"key": "size", "options": [{"value": "1", "label": "L"}]},
        {
            "key": "color",
            "options": [{"value": "2", "label": "قرمز"}, {"value": "3", "label": "آبی"}],
        },
    ]
    rows = [
        {
            "simpleId": 10,
            "optionValues": {"size": 1, "color": 2},
            "available": True,
            "qty": 1,
            "price": "$9:props:children:props:product:price",
            "sellerName": "Shop A",
            "images": [{"src": red, "alt": "تیشرت قرمز"}],
        },
        {
            "simpleId": 11,
            "optionValues": {"size": 1, "color": 3},
            "available": True,
            "qty": 2,
            "price": {"final": 120000},
            "sellerName": "Shop A",
            "images": [{"src": blue, "alt": "تیشرت آبی"}],
        },
        {
            "simpleId": 12,
            "optionValues": {"size": 999, "color": 2},
            "available": True,
            "qty": 2,
            "price": {"final": 100000},
            "images": [{"src": red, "alt": "تیشرت قرمز"}],
        },
    ]
    if single_color:
        options = options[:1]
        rows = rows[:1]
        rows[0]["optionValues"].pop("color")
    product = {
        "id": "100",
        "slug": "mp-fixture",
        "title": "تیشرت مردانه",
        "categoryPath": "men/clothes/t-shirt",
        "brand": {"name": "Example"},
        "price": {"final": 100000},
        "options": options,
        "superAttributes": [{"code": x["key"]} for x in options],
        "specs": [{"label": "رنگ", "value": "قرمز"}],
        "gallery": [{"src": red, "alt": "تیشرت قرمز"}],
        "variants": rows,
    }
    state = "0:T6,hello!9:" + json.dumps(
        ["$", "$L2c", None, {"product": product}], ensure_ascii=False
    )
    schema = {
        "@type": "Product",
        "offers": {
            "url": URL,
            "price": 123 if conflicting_price else 1000000,
            "priceCurrency": "IRR",
            "itemCondition": "https://schema.org/NewCondition",
        },
    }
    return f'<script type="application/ld+json">{json.dumps(schema)}</script><script>self.__next_f.push({json.dumps([1, state])})</script>'


@pytest.mark.django_db
def test_modiseh_extracts_selected_options_and_currency():
    Category.objects.create(slug="clothing", name="Clothing")
    source = Source(base_url="https://www.modiseh.com", adapter="modiseh")
    record = next(ModisehCrawler(source).parse_html(product_page(), URL))
    _, prepared, _ = _prepare(source, record)
    assert [(v["attributes"].get("size"), o["color"], o["price_toman"]) for v, o in prepared] == [
        ("l", "قرمز", 100000),
        ("l", "آبی", 120000),
        (None, "قرمز", None),
    ]
    assert prepared[0][0]["image_color_confirmed"] and prepared[1][0]["image_color_confirmed"]
    assert prepared[0][1]["merchant_name"] == "Shop A"


def test_modiseh_rejects_shared_photos_and_conflicting_currency():
    source = Source(base_url="https://www.modiseh.com", adapter="modiseh")
    record = next(ModisehCrawler(source).parse_html(product_page(same_photo=True), URL))
    assert not any(v.get("_image_color_confirmed") for v in record["variants"])
    assert not any(v["price"] for v in record["variants"])
    with pytest.raises(CrawlError, match="price"):
        next(ModisehCrawler(source).parse_html(product_page(conflicting_price=True), URL))
    record = next(ModisehCrawler(source).parse_html(product_page(single_color=True), URL))
    assert record["variants"][0]["color"] == "قرمز"
