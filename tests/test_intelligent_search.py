from io import StringIO

import numpy as np
import pytest
from django.core.management import call_command
from django.urls import reverse
from PIL import Image

from catalog.management.commands import index_search_images
from catalog.models import BaseProduct, Category, Offer, ProductPage, Source, SourceVariant, Store
from catalog.services import query_intent, visual_search
from catalog.services.search import parse_query, search_products
from matching.llm import AdjudicationUnavailable

pytestmark = pytest.mark.django_db


def test_budget_requires_the_same_current_offer_and_uses_integer_toman(client):
    category = Category.objects.create(slug="phone", name="موبایل")
    store = Store.objects.create(name="فروشگاه", slug="shop")
    source = Source.objects.create(store=store, key="shop", base_url="https://shop.example")
    page = ProductPage.objects.create(source=source, external_id="p", url="https://shop.example/p")
    product = BaseProduct.objects.create(
        category=category, title="گوشی Z", model="Z", identity_key="z"
    )
    variant = SourceVariant.objects.create(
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
        page = ProductPage.objects.create(
            source=source, external_id=str(index), url=f"https://shop.example/{index}"
        )
        variant = SourceVariant.objects.create(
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
        page = ProductPage.objects.create(source=source, external_id=str(index), url=url)
        variant = SourceVariant.objects.create(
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
    product = BaseProduct.objects.create(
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
    assert BaseProduct.objects.count() == 1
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
