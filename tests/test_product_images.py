import json
import os
import time
from io import BytesIO

import pytest
from django.urls import reverse
from PIL import Image

from catalog.models import Category, Offer, Source, SourceVariant, Store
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
    variant = SourceVariant.objects.get()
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
    assert local_url not in home.content.decode()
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
