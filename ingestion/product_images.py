"""Download public product photos once and refresh them during scheduled crawls."""

import hashlib
import logging
import os
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from urllib.parse import urlsplit

from django.conf import settings
from PIL import Image

from catalog.models import RetailerVariant

from .http import CrawlError, SafeHTTPClient, validate_source_url

logger = logging.getLogger(__name__)

FORMATS = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif", "AVIF": "avif"}
CONTENT_TYPES = {
    "jpg": "image/jpeg",
    **{ext: "image/" + ext for ext in FORMATS.values() if ext != "jpg"},
}
HTTP_POLICY = {"timeout_seconds": 8, "retries": 1, "max_response_bytes": 5 * 1024 * 1024}


def image_file(key, extension):
    return Path(settings.DATA_DIR) / "product-images" / f"{key}.{extension}"


def _image_key(url):
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def cached_image_file(url):
    if not isinstance(url, str) or not url:
        return None
    return cached_original_for_key(_image_key(url))


def cached_original_for_key(key):
    candidates = [image_file(key, ext) for ext in CONTENT_TYPES]
    files = [path for path in candidates if path.is_file()]
    return max(files, key=lambda path: path.stat().st_mtime, default=None)


def _image_origins(source):
    # Third-party image hosts are explicit merchant CDN origins. Generic sources
    # may fetch images on their own configured origin, never arbitrary hosts from HTML.
    origins = [source.base_url.rstrip("/")]
    if source.adapter == "farnaa" and urlsplit(source.base_url).hostname == "farnaa.com":
        origins.append("https://media.farnaa.com")
    if source.adapter == "jsonld" and urlsplit(source.base_url).hostname == "www.didnegar.com":
        origins.append("https://static.didnegar.com")
    if source.adapter == "modiseh" and urlsplit(source.base_url).hostname == "www.modiseh.com":
        origins.append("https://cdn.modiseh.com")
    return [
        SimpleNamespace(base_url=origin, config=HTTP_POLICY, allow_private_hosts=False)
        for origin in origins
    ]


def _image_source(origins, url):
    for origin in origins:
        try:
            parts, _ = validate_source_url(origin, url, resolve=False)
            if parts.port not in {None, 80, 443}:
                continue
        except CrawlError:
            continue
        return origin
    return None


def _store_image(url, payload):
    with Image.open(BytesIO(payload)) as image:
        extension = FORMATS.get(image.format)
        if not extension or image.width * image.height > 20_000_000:
            raise CrawlError("Unsupported or oversized product image")
        image.verify()
    destination = image_file(_image_key(url), extension)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    # If image downloads are enabled in the future, derive the card version
    # during ingestion, never synchronously in a browser request.
    from .product_thumbnails import build_thumbnail

    build_thumbnail(destination)


def cache_source_images(source):
    """Cache current source-variant photos independently of price ingestion failures."""
    from .merchants import robots_client

    if not settings.CRAWL_IMAGE_DOWNLOAD_ENABLED:
        return {"status": "disabled", "downloaded": 0}
    urls = set(
        RetailerVariant.objects.filter(page__source=source, is_current=True)
        .exclude(image_url="")
        .values_list("image_url", flat=True)
    )
    summary = {"images": len(urls), "downloaded": 0, "cached": 0, "failed": 0, "unsupported": 0}
    origins = _image_origins(source)
    refresh_days = settings.CRAWL_IMAGE_REFRESH_DAYS
    grouped = defaultdict(list)
    for url in sorted(urls):
        cached = cached_image_file(url)
        if cached and (
            refresh_days == 0 or time.time() - cached.stat().st_mtime < refresh_days * 86400
        ):
            summary["cached"] += 1
            continue
        image_source = _image_source(origins, url)
        if image_source is None:
            summary["unsupported"] += 1
            continue
        grouped[image_source.base_url].append((image_source, url))

    def download(item, guard):
        image_source, url = item
        try:
            payload = SafeHTTPClient(image_source).get(
                url, content_types=tuple(CONTENT_TYPES.values()), url_guard=guard, binary=True
            )
            _store_image(url, payload)
            return True
        except (CrawlError, OSError, ValueError, Image.DecompressionBombError) as error:
            logger.warning(
                "Product image download failed for %s: %s", source.key, type(error).__name__
            )
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        for items in grouped.values():
            try:
                _, guard = robots_client(items[0][0])
            except CrawlError as error:
                logger.warning(
                    "Product image origin unavailable for %s: %s", source.key, type(error).__name__
                )
                summary["failed"] += len(items)
                continue
            for success in pool.map(lambda item: download(item, guard), items):
                summary["downloaded" if success else "failed"] += 1
    return summary
