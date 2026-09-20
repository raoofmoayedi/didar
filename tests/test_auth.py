"""Role-aware account login, form feedback, and session protection."""

from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from django.contrib.auth import SESSION_KEY, get_user_model
from django.test import Client
from django.urls import reverse

pytestmark = pytest.mark.django_db

PASSWORD = "synthetic-staff-login-password"


@pytest.fixture
def staff_account():
    return get_user_model().objects.create_user(
        "auth-review-staff", password=PASSWORD, is_staff=True
    )


def document(response):
    return BeautifulSoup(response.content, "html.parser")


def test_anonymous_operations_redirect_preserves_requested_path(client):
    response = client.get(reverse("operations"), {"q": "camera"})
    assert response.status_code == 302
    destination = urlsplit(response.url)
    assert destination.path == reverse("login")
    assert parse_qs(destination.query)["next"] == [reverse("operations") + "?q=camera"]
    assert SESSION_KEY not in client.session


@pytest.mark.parametrize(
    ("is_staff", "is_active", "password"),
    [
        (False, False, PASSWORD),
        (True, False, PASSWORD),
        (False, True, "wrong-password"),
        (True, True, "wrong-password"),
    ],
)
def test_login_rejects_inactive_accounts_and_wrong_credentials(
    client, is_staff, is_active, password
):
    user = get_user_model().objects.create_user(
        "rejected-account", password=PASSWORD, is_staff=is_staff, is_active=is_active
    )
    response = client.post(reverse("login"), {"username": user.username, "password": password})
    assert response.status_code == 200
    assert SESSION_KEY not in client.session
    assert response.context["form"].non_field_errors()
    page = document(response)
    assert page.select_one('.login-page [role="alert"]')
    for error in response.context["form"].non_field_errors():
        assert error in page.get_text()
    assert page.select_one('[name="username"]')["value"] == user.username
    assert not page.select_one('[name="password"]').get("value")


@pytest.mark.parametrize(
    ("next_url", "expected"),
    [
        ("", "/operations/"),
        ("/search/?q=monitor", "/search/?q=monitor"),
        ("https://other.example/account", "/operations/"),
        ("//other.example/account", "/operations/"),
        ("javascript:alert(1)", "/operations/"),
    ],
)
def test_staff_login_accepts_only_safe_redirects(client, staff_account, next_url, expected):
    response = client.post(
        reverse("login"),
        {"username": staff_account.username, "password": PASSWORD, "next": next_url},
    )
    assert response.status_code == 302
    assert response.url == expected
    assert client.session[SESSION_KEY] == str(staff_account.pk)


@pytest.mark.parametrize(
    "next_url",
    ["", "https://other.example/account", "//other.example/account", "javascript:alert(1)"],
)
def test_active_ordinary_user_logs_in_to_account_with_safe_default(client, next_url):
    account = get_user_model().objects.create_user("ordinary-member", password=PASSWORD)
    response = client.post(
        reverse("login"),
        {"username": account.username, "password": PASSWORD, "next": next_url},
    )
    assert response.status_code == 302 and response.url == reverse("account")
    assert client.session[SESSION_KEY] == str(account.pk)
    assert client.get(reverse("account")).status_code == 200
    assert client.get(reverse("operations")).status_code == 403
    assert client.get(reverse("site_suggestions")).status_code == 403
    account.refresh_from_db()
    assert not account.is_staff and not account.is_superuser


def test_ordinary_user_can_return_to_safe_public_destination_after_login(client):
    account = get_user_model().objects.create_user("returning-member", password=PASSWORD)
    destination = reverse("site_suggest")
    response = client.post(
        reverse("login"),
        {"username": account.username, "password": PASSWORD, "next": destination},
    )
    assert response.status_code == 302 and response.url == destination
    assert client.session[SESSION_KEY] == str(account.pk)


def test_login_self_destination_does_not_loop_or_return_server_error(client, staff_account):
    response = client.post(
        reverse("login"),
        {"username": staff_account.username, "password": PASSWORD, "next": reverse("login")},
        follow=True,
    )
    assert response.status_code == 200
    assert len(response.redirect_chain) == 1
    assert client.session[SESSION_KEY] == str(staff_account.pk)
    assert not document(response).select_one('.login-page [name="password"]')


def test_failed_login_preserves_escaped_username_but_never_password(client):
    username = '<svg onload="alert(1)">'
    password = "never-render-this-password"
    response = client.post(reverse("login"), {"username": username, "password": password})
    assert response.status_code == 200
    page = document(response)
    assert page.select_one('[name="username"]')["value"] == username
    assert not page.select("svg[onload]")
    assert not page.select_one('[name="password"]').get("value")
    assert password not in response.content.decode()
    assert SESSION_KEY not in client.session


@pytest.mark.parametrize(
    ("username", "password", "invalid_field"),
    [("", PASSWORD, "username"), ("staff", "", "password"), ("x" * 151, PASSWORD, "username")],
)
def test_invalid_fields_have_visible_associated_error_feedback(
    client, username, password, invalid_field
):
    response = client.post(reverse("login"), {"username": username, "password": password})
    assert response.status_code == 200
    page = document(response)
    field = page.select_one(f'[name="{invalid_field}"]')
    assert field.get("aria-invalid") == "true"
    descriptions = field.get("aria-describedby", "").split()
    assert descriptions
    described_text = " ".join(page.find(id=identifier).get_text() for identifier in descriptions)
    for error in response.context["form"][invalid_field].errors:
        assert error in described_text
    assert page.select_one('.login-page [role="alert"]')
    assert SESSION_KEY not in client.session


def test_authenticated_staff_login_page_provides_continuation_without_false_denial(
    client, staff_account
):
    client.force_login(staff_account)
    response = client.get(reverse("login"), {"next": reverse("operations")})
    assert response.status_code == 200
    page = document(response)
    assert not page.select_one('.login-page [name="password"]')
    assert page.select_one(f'.login-page a[href="{reverse("operations")}"]')
    assert "حساب شما به این بخش دسترسی ندارد" not in page.get_text()


def test_authenticated_ordinary_login_page_continues_to_own_account(client):
    account = get_user_model().objects.create_user("already-signed-in-member")
    client.force_login(account)
    response = client.get(reverse("login"))
    assert response.status_code == 200
    page = document(response)
    assert not page.select_one('.login-page [name="password"]')
    assert page.select_one(f'.login-page a[href="{reverse("account")}"]')
    assert not page.select_one(f'.login-page a[href="{reverse("operations")}"]')
    assert "حساب فعلی دسترسی مدیریتی ندارد" not in page.get_text()


@pytest.mark.parametrize("is_staff", [False, True])
def test_all_authenticated_sessions_can_logout_from_public_header(client, is_staff):
    account = get_user_model().objects.create_user("existing-session", is_staff=is_staff)
    client.force_login(account)
    response = client.get(reverse("home"))
    assert response.status_code == 200
    page = document(response)
    forms = page.select(f'header form[action="{reverse("logout")}"]')
    assert len(forms) == 1
    assert forms[0].get("method", "").lower() == "post"
    assert forms[0].select_one('[name="csrfmiddlewaretoken"]')
    assert forms[0].select_one('button[type="submit"]')
    if not is_staff:
        assert not page.select_one(f'header a[href="{reverse("login")}"]')
        assert client.get(reverse("operations")).status_code == 403


def test_login_and_logout_require_csrf_and_logout_clears_the_session(staff_account):
    client = Client(enforce_csrf_checks=True)
    credentials = {"username": staff_account.username, "password": PASSWORD}
    rejected_login = client.post(reverse("login"), credentials)
    assert rejected_login.status_code == 403
    assert SESSION_KEY not in client.session

    login_page = document(client.get(reverse("login")))
    token = login_page.select_one('[name="csrfmiddlewaretoken"]')["value"]
    accepted_login = client.post(reverse("login"), {**credentials, "csrfmiddlewaretoken": token})
    assert accepted_login.status_code == 302
    assert client.session[SESSION_KEY] == str(staff_account.pk)

    assert client.get(reverse("logout")).status_code == 405
    assert client.session[SESSION_KEY] == str(staff_account.pk)
    assert client.post(reverse("logout")).status_code == 403
    assert client.session[SESSION_KEY] == str(staff_account.pk)

    operations = document(client.get(reverse("operations")))
    logout_forms = operations.select(f'form[action="{reverse("logout")}"]')
    assert len(logout_forms) == 1
    logout_token = logout_forms[0].select_one('[name="csrfmiddlewaretoken"]')["value"]
    accepted_logout = client.post(
        reverse("logout"), {"csrfmiddlewaretoken": logout_token, "next": "//other.example/"}
    )
    assert accepted_logout.status_code == 302
    assert accepted_logout.url == reverse("home")
    assert SESSION_KEY not in client.session
    assert client.get(reverse("operations")).status_code == 302
