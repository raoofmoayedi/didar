"""Validate external links without resolving or contacting the destination."""

from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme


def source_product_url(page):
    """Expose only the product URL belonging to its configured source origin."""
    from ingestion.http import CrawlError, validate_source_url

    url = safe_http_url(page.url)
    if not url:
        return ""
    try:
        validate_source_url(page.source, url, resolve=False)
    except CrawlError:
        return ""
    return url


def safe_http_url(value):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return ""
    if "\\" in value or any(
        character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value
    ):
        return ""
    try:
        URLValidator(schemes=["http", "https"])(value)
        parts = urlsplit(value)
        if parts.username is not None or parts.password is not None:
            return ""
        if parts.port is not None and not 1 <= parts.port <= 65535:
            return ""
        if not url_has_allowed_host_and_scheme(value, allowed_hosts={parts.netloc}):
            return ""
    except (ValueError, TypeError, ValidationError):
        return ""
    return value


def display_image_url(value, thumbnail=False):
    """Prefer the locally downloaded original photo while retaining its source URL."""
    from ingestion.product_images import cached_image_file

    url = safe_http_url(value)
    if not url:
        return ""
    cached = cached_image_file(url)
    if cached:
        if thumbnail:
            from ingestion.product_thumbnails import cached_thumbnail_file

            derivative = cached_thumbnail_file(cached)
            if derivative:
                return reverse("product_thumbnail", args=[cached.stem, derivative[0]])
        return reverse("product_image", args=[cached.stem, cached.suffix[1:]])
    return url
