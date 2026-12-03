import json
import os
import time
from io import BytesIO

import pytest
from django.urls import reverse
from PIL import Image

from catalog.models import Category, Offer, RetailerVariant, Source, Store
from ingestion.http import SafeHTTPClient
from ingestion.product_images import _store_image, cache_source_images, cached_image_file
from ingestion.services import crawl_source
from web.url_safety import display_image_url


def test_disabled_photo_downloads_keep_cached_and_remote_image_links(
    settings, tmp_path, monkeypatch
):
    settings.DATA_DIR = tmp_path
    settings.CRAWL_IMAGE_DOWNLOAD_ENABLED = False
    monkeypatch.setattr(
        SafeHTTPClient, "get", lambda *args, **kwargs: pytest.fail("Unexpected photo request")
    )
    assert cache_source_images(None) == {"status": "disabled", "downloaded": 0}
    remote = "https://shop.example/product.jpg"
    assert display_image_url(remote) == remote
    buffer = BytesIO()
    Image.new("RGB", (4, 3), "blue").save(buffer, format="PNG")
    _store_image(remote, buffer.getvalue())
    assert display_image_url(remote).startswith("/product-images/")
    assert cache_source_images(None) == {"status": "disabled", "downloaded": 0}
    assert cached_image_file(remote).read_bytes() == buffer.getvalue()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("origin", "photo_origin"),
    [
        ("https://shop.example", "https://shop.example"),
        ("https://www.didnegar.com", "https://static.didnegar.com"),
    ],
)
def test_crawl_caches_original_photo_and_serves_it_to_shoppers(
    client, settings, tmp_path, monkeypatch, origin, photo_origin
):
    settings.DATA_DIR = tmp_path
    Category.objects.create(slug="phone", name="Phone")
    store = Store.objects.create(name="Example", slug="image-shop")
    product_url = origin + "/product/1"
    photo_url = photo_origin + "/images/phone.webp"
    source = Source.objects.create(
        store=store,
        key="image-shop",
        base_url=origin,
        adapter="jsonld",
        config={
            "urls": [product_url],
            "defaults": {"category": "phone"},
            "cache_images": True,
        },
    )
    schema = {
        "@type": "Product",
        "sku": "phone-1",
        "name": "Example phone",
        "image": photo_url,
        "offers": {"@type": "Offer", "price": 55000, "priceCurrency": "IRT"},
    }
    buffer = BytesIO()
    Image.new("RGB", (4, 3), "blue").save(buffer, format="WEBP")
    original = buffer.getvalue()
    downloads = []

    def get(http, url, **kwargs):
        http.last_url = url
        if url.endswith("/robots.txt"):
            return "User-agent: *\nAllow: /"
        if url == product_url:
            return '<script type="application/ld+json">' + json.dumps(schema) + "</script>"
        assert url == photo_url and kwargs["binary"] is True
        kwargs["url_guard"](url)
        downloads.append(url)
        return original

    monkeypatch.setattr(SafeHTTPClient, "get", get)
    first = crawl_source(source)
    assert first["status"] == "success"
    assert first["coverage"]["image_cache"]["downloaded"] == 1
    variant = RetailerVariant.objects.get()
    assert variant.image_url == photo_url
    assert cached_image_file(photo_url).read_bytes() == original
    second = crawl_source(source)
    assert second["coverage"]["image_cache"]["cached"] == 1
    assert downloads == [photo_url]
    settings.CRAWL_IMAGE_REFRESH_DAYS = 0
    old = time.time() - 3 * 86400
    os.utime(cached_image_file(photo_url), (old, old))
    assert cache_source_images(source)["cached"] == 1
    assert downloads == [photo_url]
    local_url = display_image_url(photo_url)
    assert local_url.startswith("/product-images/")
    response = client.get(local_url)
    assert response.status_code == 200 and response["Content-Type"] == "image/webp"
    assert b"".join(response.streaming_content) == original
    offer = Offer.objects.get()
    home = client.get(reverse("home"))
    assert home.status_code == 200
    assert local_url in home.content.decode()
    for url in (
        reverse("store", args=[store.slug]),
        reverse("offer", args=[offer.pk]),
    ):
        response = client.get(url)
        assert response.status_code == 200
        assert local_url in response.content.decode()

    variant.image_url = "https://unrelated.example/other.png"
    variant.save(update_fields=["image_url"])
    summary = cache_source_images(source)
    assert summary["unsupported"] == 1
    assert downloads == [photo_url]

@pytest.mark.django_db
def test_card_webp_is_smaller_and_original_is_unchanged(client, settings, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from django.template.loader import render_to_string

    from ingestion.product_thumbnails import build_thumbnail, cached_thumbnail_file

    settings.DATA_DIR = tmp_path
    monkeypatch.setattr(
        SafeHTTPClient, "get", lambda *args, **kwargs: pytest.fail("Unexpected download")
    )
    url = "https://shop.example/card.png"
    # An uncompressed original with an aspect ratio and transparent background.
    picture = Image.new("RGBA", (900, 600), (0, 0, 0, 0))
    picture.paste((44, 100, 180, 255), (150, 100, 750, 500))
    buffer = BytesIO()
    picture.save(buffer, format="PNG", compress_level=0)
    data = buffer.getvalue()
    _store_image(url, data)
    original = cached_image_file(url)
    assert original.read_bytes() == data
    assert build_thumbnail(original) == "cached"
    version, derivative = cached_thumbnail_file(original)
    assert derivative.stat().st_size < original.stat().st_size
    with Image.open(derivative) as thumb:
        assert thumb.format == "WEBP"
        assert thumb.size == (320, 213)
        assert thumb.getpixel((0, 0))[3] == 0
        color = thumb.getpixel((160, 106))
        assert all(abs(a - b) < 8 for a, b in zip(color, (44, 100, 180, 255)))

    original_url = display_image_url(url)
    small_url = display_image_url(url, thumbnail=True)
    assert small_url == reverse("product_thumbnail", args=[original.stem, version])
    product = SimpleNamespace(title="Phone", image_url=url)
    card = render_to_string("web/components/card_art.html", {
        "visual_product": product, "category_slug": "phone", "card_url": "/product/1/"
    })
    detail = render_to_string("web/product_visual.html", {
        "visual_product": product, "category_slug": "phone", "eager": True
    })
    assert small_url in card and original_url not in card
    assert original_url in detail and small_url not in detail
    response = client.get(small_url)
    assert response.status_code == 200 and response["Content-Type"] == "image/webp"
    assert "immutable" in response["Cache-Control"]
    assert b"".join(response.streaming_content) == derivative.read_bytes()
    response.close()
    head = client.head(small_url)
    assert head.status_code == 200
    head.close()
    original_response = client.get(original_url)
    assert b"".join(original_response.streaming_content) == data
    original_response.close()
    derivative.unlink()
    assert display_image_url(url, thumbnail=True) == original_url
    assert client.get(small_url).url == original_url
    assert display_image_url("https://shop.example/no-local.jpg", thumbnail=True) == (
        "https://shop.example/no-local.jpg"
    )


def test_changed_photo_never_reuses_old_thumbnail(settings, tmp_path):
    from ingestion.product_thumbnails import build_thumbnail, cached_thumbnail_file

    settings.DATA_DIR = tmp_path
    url = "https://shop.example/refresh.png"
    first = BytesIO()
    Image.new("RGB", (600, 400), "red").save(first, "PNG", compress_level=0)
    _store_image(url, first.getvalue())
    original = cached_image_file(url)
    _, old = cached_thumbnail_file(original)
    first_url = display_image_url(url, thumbnail=True)
    # An original replacement outside ingestion cannot expose the old derivative.
    second = BytesIO()
    Image.new("RGB", (700, 400), "blue").save(second, "PNG", compress_level=0)
    original.write_bytes(second.getvalue())
    assert cached_thumbnail_file(original) is None
    assert display_image_url(url, thumbnail=True) == display_image_url(url)
    assert build_thumbnail(original) == "created"
    assert display_image_url(url, thumbnail=True) != first_url
    assert old.exists()
    original.write_bytes(b"corrupt")
    assert build_thumbnail(original) == "skipped"
    assert display_image_url(url, thumbnail=True) == display_image_url(url)

@pytest.mark.django_db
def test_thumbnail_backfill_uses_only_existing_public_photo(settings, tmp_path, monkeypatch):
    from io import StringIO

    from django.core.management import call_command

    from catalog.models import CatalogProduct
    from ingestion.product_thumbnails import cached_thumbnail_file

    settings.DATA_DIR = tmp_path
    settings.CATALOG_HIDE_UNPRICED = False
    settings.CRAWL_IMAGE_DOWNLOAD_ENABLED = False
    monkeypatch.setattr(
        SafeHTTPClient, "get", lambda *args, **kwargs: pytest.fail("Unexpected download")
    )
    cat = Category.objects.create(slug="phone", name="Phone")
    url = "https://shop.example/original.png"
    CatalogProduct.objects.create(
        category=cat, title="Phone", brand="Example", model="123",
        identity_key="test-thumbnail", image_url=url,
    )
    buffer = BytesIO()
    Image.new("RGB", (800, 600), "blue").save(buffer, "PNG", compress_level=0)
    _store_image(url, buffer.getvalue())
    original = cached_image_file(url)
    cached_thumbnail_file(original)[1].unlink()
    output = StringIO()
    call_command("build_product_thumbnails", stdout=output)
    report = json.loads(output.getvalue())
    assert report["created"] == 1
    assert report["thumbnail_bytes"] < report["original_bytes"]
    assert original.read_bytes() == buffer.getvalue()
    assert cached_thumbnail_file(original)
