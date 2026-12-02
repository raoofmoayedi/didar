"""Short-lived shared HTML for anonymous catalog browsing and exact search URLs."""

import hashlib
from functools import wraps

from django.conf import settings
from django.core.cache.backends.locmem import LocMemCache
from django.http import HttpResponse

_browse_cache = LocMemCache("anonymous-catalog-pages", {"OPTIONS": {"MAX_ENTRIES": 64}})


def public_browse_cache(view=None, *, include_queries=False):
    """Cache only public pages, with every search/filter parameter in the key."""
    if view is None:
        return lambda func: public_browse_cache(func, include_queries=include_queries)

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        timeout = settings.CATALOG_PUBLIC_CACHE_SECONDS
        if (
            not timeout
            or request.method != "GET"
            or (request.GET and not include_queries)
            or len(request.META.get("QUERY_STRING", "")) > 2048
            or request.user.is_authenticated
            or set(request.COOKIES) - {settings.CSRF_COOKIE_NAME}
            or request.session.session_key
        ):
            return view(request, *args, **kwargs)

        key = hashlib.sha256(
            repr(
                (
                    request.get_host(),
                    request.scheme,
                    request.path,
                    request.META.get("QUERY_STRING", "") if include_queries else "",
                    settings.CATALOG_DEMO_ENABLED,
                    settings.CATALOG_CLOTHING_ENABLED,
                    settings.CATALOG_NETWORK_ENABLED,
                    settings.CATALOG_CAMERA_ENABLED,
                    settings.CATALOG_WATCH_MIN_PRICE_TOMAN,
                    settings.CATALOG_CONSOLE_MIN_PRICE_TOMAN,
                    settings.CATALOG_HIDE_UNPRICED,
                    settings.CATALOG_NON_APPLE_REGISTRY_DEFAULT,
                )
            ).encode()
        ).hexdigest()
        cached = _browse_cache.get(key)
        if cached is not None:
            content, content_type = cached
            return HttpResponse(content, content_type=content_type)

        response = view(request, *args, **kwargs)
        # Store only the public HTML body. Middleware runs for every response;
        # never store session state, tokens, cookies, or private response headers.
        if (
            response.status_code == 200
            and not response.streaming
            and not response.cookies
            and set(response.headers) == {"Content-Type"}
            and not request.session.modified
            and not request.META.get("CSRF_COOKIE_NEEDS_UPDATE")
            and b"csrfmiddlewaretoken" not in response.content
        ):
            _browse_cache.set(key, (response.content, response["Content-Type"]), timeout=timeout)
        return response

    return wrapped
