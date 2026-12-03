"""Short-lived public catalog data and anonymous HTML caches."""

import hashlib
import ipaddress
import logging
import threading
from contextvars import ContextVar
from functools import wraps
from importlib import import_module
from io import BytesIO

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.cache.backends.locmem import LocMemCache
from django.core.handlers.wsgi import WSGIRequest
from django.db import connections
from django.http import HttpResponse

_browse_cache = LocMemCache("anonymous-catalog-pages", {"OPTIONS": {"MAX_ENTRIES": 64}})
_force_refresh = ContextVar("public_home_refresh", default=False)
logger = logging.getLogger(__name__)


def _catalog_policy_key():
    return (
        settings.CATALOG_DEMO_ENABLED,
        settings.CATALOG_CLOTHING_ENABLED,
        settings.CATALOG_NETWORK_ENABLED,
        settings.CATALOG_CAMERA_ENABLED,
        settings.CATALOG_WATCH_MIN_PRICE_TOMAN,
        settings.CATALOG_CONSOLE_MIN_PRICE_TOMAN,
        settings.CATALOG_PHONE_MIN_PRICE_TOMAN,
        settings.CATALOG_AUDIO_MIN_PRICE_TOMAN,
        settings.CATALOG_HIDE_UNPRICED,
        settings.CATALOG_NON_APPLE_REGISTRY_DEFAULT,
        settings.PRICE_MAX_AGE_HOURS,
    )


def cached_home_catalog(build):
    """Share only the request-independent homepage catalog, not user markup."""
    timeout = settings.CATALOG_PUBLIC_CACHE_SECONDS
    if timeout <= 0:
        return build()
    key = "home-data:" + hashlib.sha256(repr(_catalog_policy_key()).encode()).hexdigest()
    cached = None if _force_refresh.get() else _browse_cache.get(key)
    if cached is not None:
        return cached
    data = build()
    _browse_cache.set(key, data, timeout=timeout)
    return data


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
                    _catalog_policy_key(),
                )
            ).encode()
        ).hexdigest()
        cached = None if _force_refresh.get() else _browse_cache.get(key)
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


def warm_public_home_once(host, *, secure=True):
    """Build the anonymous homepage before a visitor asks for it.

    This flag is process-local, not a header or a public URL option. Use
    exactly the same cache validation and fresh catalog reads as normal GETs.
    """
    from catalog.services.visibility import public_visibility_scope
    from web.views import home

    request = WSGIRequest(
        {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": "/",
            "SCRIPT_NAME": "",
            "QUERY_STRING": "",
            "SERVER_NAME": host,
            "SERVER_PORT": "443" if secure else "80",
            "SERVER_PROTOCOL": "HTTP/1.1",
            "HTTP_HOST": host,
            "wsgi.url_scheme": "https" if secure else "http",
            "wsgi.input": BytesIO(),
        }
    )
    request.user = AnonymousUser()
    request.session = import_module(settings.SESSION_ENGINE).SessionStore()
    token = _force_refresh.set(True)
    try:
        with public_visibility_scope(prepare=True):
            return home(request)
    finally:
        _force_refresh.reset(token)


def _public_home_hosts():
    domains = []
    for value in settings.ALLOWED_HOSTS:
        host = value.strip().lower()
        if not host or host.startswith((".", "*")) or "." not in host:
            continue
        try:
            ipaddress.ip_address(host)
        except ValueError:
            domains.append(host)
    return tuple(dict.fromkeys(domains))[:2]


def start_public_home_prewarm():
    """The first visitor need not be the worker that builds the public page."""
    timeout = settings.CATALOG_PUBLIC_CACHE_SECONDS
    if settings.DEBUG or not settings.CATALOG_PREWARM_HOME or timeout < 10:
        return
    hosts = _public_home_hosts()
    if not hosts:
        return

    def refresh():
        rendered = 0
        try:
            for host in hosts:
                response = warm_public_home_once(host)
                if response.status_code != 200:
                    logger.warning("Public homepage prewarm returned %s", response.status_code)
                else:
                    rendered += 1
        except Exception:
            logger.warning("Public homepage prewarm failed; normal requests remain available")
        finally:
            # The timer has its own DB connection; don't hold idle connections.
            connections.close_all()
        return rendered

    # Populate before the WSGI application begins accepting traffic.
    logger.info("Public homepage prepared before traffic: %d host(s)", refresh())

    def prepare_search():
        from catalog.services.search import warm_search_catalog
        from catalog.services.visibility import public_visibility_scope

        try:
            with public_visibility_scope(use_prepared=True):
                warm_search_catalog()
        except Exception:
            logger.warning("Search prewarm failed; normal searches remain available")
        finally:
            connections.close_all()

    prepare_search()

    def periodic():
        pause = threading.Event()
        elapsed = 0
        interval = max(5, timeout // 2)
        while not pause.wait(interval):
            refresh()
            elapsed += interval
            if elapsed >= 60:
                prepare_search()
                elapsed = 0

    threading.Thread(target=periodic, name="public-home-prewarm", daemon=True).start()
