from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse

from web.browse_cache import (
    _browse_cache,
    cached_home_catalog,
    public_browse_cache,
    warm_public_home_once,
)


@pytest.fixture
def cached_view(settings):
    settings.CATALOG_PUBLIC_CACHE_SECONDS = 30
    _browse_cache.clear()
    render = Mock(side_effect=lambda request: HttpResponse(f"render {render.call_count}"))
    yield public_browse_cache(render), render
    _browse_cache.clear()


def anonymous_request(rf, path="/", *, cookies=None, authenticated=False, session_key=None):
    request = rf.get(path)
    request.user = SimpleNamespace(is_authenticated=True) if authenticated else AnonymousUser()
    request.session = SimpleNamespace(session_key=session_key, modified=False)
    request.COOKIES = cookies or {}
    return request


def test_reuses_only_same_public_unfiltered_page(rf, cached_view, settings):
    view, render = cached_view
    first = view(anonymous_request(rf))
    second = view(anonymous_request(rf, cookies={settings.CSRF_COOKIE_NAME: "empty"}))
    assert first.content == second.content and render.call_count == 1
    assert view(anonymous_request(rf, "/category/phone/")).content != first.content
    for _ in range(2):
        view(anonymous_request(rf, "/category/phone/?brand=Apple"))
    assert render.call_count == 4


@pytest.mark.parametrize(
    "private_state",
    [{"authenticated": True}, {"session_key": "example"}, {"cookies": {"messages": "x"}}],
)
def test_never_uses_or_populates_cache_for_private_state(rf, cached_view, private_state):
    view, render = cached_view
    public = view(anonymous_request(rf))
    for _ in range(2):
        response = view(anonymous_request(rf, **private_state))
        assert response.content != public.content
    assert render.call_count == 3
    assert view(anonymous_request(rf)).content == public.content


def test_does_not_cache_tokens_cookies_errors_or_private_headers(rf, cached_view):
    view, render = cached_view
    responses = [
        HttpResponse('<input name="csrfmiddlewaretoken">'),
        HttpResponse("missing", status=404),
        HttpResponse("private", headers={"Cache-Control": "no-store"}),
        HttpResponse("cookie"),
    ]
    responses[-1].set_cookie("test", "secret")
    render.side_effect = responses
    for response in responses:
        assert view(anonymous_request(rf)) is response
    assert render.call_count == 4


def test_search_cache_keys_include_every_query_parameter(rf, settings):
    settings.CATALOG_PUBLIC_CACHE_SECONDS = 30
    _browse_cache.clear()
    render = Mock(side_effect=lambda request: HttpResponse(f"render {render.call_count}"))
    view = public_browse_cache(include_queries=True)(render)
    try:
        url = "/search/?q=air+m5&max_price=100000000"
        first = view(anonymous_request(rf, url))
        assert view(anonymous_request(rf, url)).content == first.content
        for other in (
            "/search/?q=air+m5&max_price=200000000",
            "/search/?q=air+m5&max_price=100000000&page=2",
            "/search/?q=iphone+17&max_price=100000000",
        ):
            assert view(anonymous_request(rf, other)).content != first.content
        assert view(anonymous_request(rf, url, authenticated=True)).content != first.content
        assert render.call_count == 5
    finally:
        _browse_cache.clear()


@pytest.mark.django_db
def test_home_cache_does_not_leak_anonymous_markup_to_signed_in_user(
    client, settings, django_user_model, monkeypatch
):
    from web import views

    settings.CATALOG_PUBLIC_CACHE_SECONDS = 30
    _browse_cache.clear()
    try:
        first = warm_public_home_once("testserver", secure=False)
        cached = client.get("/")
        assert first.status_code == cached.status_code == 200
        assert first.content == cached.content and cached.context is None
        builder = Mock(side_effect=AssertionError("Public catalog was already prepared"))
        monkeypatch.setattr(views, "_build_home_catalog_context", builder)
        user = django_user_model.objects.create_user(username="cache-user")
        client.force_login(user)
        signed_in = client.get("/")
        assert signed_in.status_code == 200
        assert b"csrfmiddlewaretoken" in signed_in.content
        assert signed_in.content != cached.content
        builder.assert_not_called()
    finally:
        _browse_cache.clear()


def test_home_catalog_data_cache_is_scoped_to_policy_and_copies_values(settings):
    settings.CATALOG_PUBLIC_CACHE_SECONDS = 30
    _browse_cache.clear()
    builder = Mock(side_effect=lambda: {"products": [builder.call_count]})
    try:
        first = cached_home_catalog(builder)
        first["products"].append("local mutation")
        assert cached_home_catalog(builder) == {"products": [1]}
        settings.CATALOG_PHONE_MIN_PRICE_TOMAN += 1
        assert cached_home_catalog(builder) == {"products": [2]}
        settings.CATALOG_PUBLIC_CACHE_SECONDS = 0
        assert cached_home_catalog(builder) == {"products": [3]}
    finally:
        _browse_cache.clear()


@pytest.mark.django_db
def test_home_is_prepared_before_the_first_browser_visit(client, settings, monkeypatch):
    from web import views

    settings.CATALOG_PUBLIC_CACHE_SECONDS = 30
    _browse_cache.clear()
    original = views.render
    render = Mock(wraps=original)
    monkeypatch.setattr(views, "render", render)
    try:
        assert warm_public_home_once("testserver", secure=False).status_code == 200
        # A second refresh rebuilds the public page even before its cache
        # expires; the real visitor never triggers this work.
        assert warm_public_home_once("testserver", secure=False).status_code == 200
        assert render.call_count == 2
        response = client.get("/")
        assert response.status_code == 200
        assert response.context is None and render.call_count == 2
    finally:
        _browse_cache.clear()

@pytest.mark.django_db
def test_first_home_response_contains_all_styles_without_extra_stylesheet_requests(client, settings):
    from bs4 import BeautifulSoup
    from django.templatetags.static import static

    from web.templatetags.market import home_critical_css

    settings.CATALOG_PUBLIC_CACHE_SECONDS = 0
    html = BeautifulSoup(client.get("/").content, "html.parser")
    style = html.select_one("#home-critical-css")
    assert style is not None
    assert not html.select('link[rel="stylesheet"]')
    css = style.get_text()
    assert css == home_critical_css()
    assert static("fonts/Vazirmatn.woff2") in css
    assert "../fonts/Vazirmatn.woff2" not in css
    assert ".home-hero" in css and ".product-grid" in css
    listing = BeautifulSoup(client.get("/search/").content, "html.parser")
    assert listing.select_one("#catalog-critical-css")
    assert not listing.select('link[rel="stylesheet"]')
    account = BeautifulSoup(client.get("/accounts/login/").content, "html.parser")
    assert account.select_one("#catalog-critical-css")
    assert not account.select('link[rel="stylesheet"]')
    compare = BeautifulSoup(client.get("/compare/").content, "html.parser")
    assert compare.select_one("#catalog-critical-css")
    assert not compare.select('link[rel="stylesheet"]')
