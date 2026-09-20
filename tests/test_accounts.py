from unittest.mock import Mock

import pytest
from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone

from catalog.models import SiteSuggestion, Source, Store
from web.account_forms import UserRegistrationForm
from web.account_views import signup

pytestmark = pytest.mark.django_db
PASSWORD = "A6!kH72rZ-planet"


def signup_data(**changes):
    return {
        "username": "ordinary-customer",
        "email": "",
        "password1": PASSWORD,
        "password2": PASSWORD,
    } | changes


@pytest.fixture
def ordinary(django_user_model):
    return django_user_model.objects.create_user("ordinary", password=PASSWORD)


def test_signup_creates_unprivileged_account_and_rotates_session(client, django_user_model):
    old_session = client.session
    old_session["catalog_preference"] = "phone"
    old_session.save()
    old_key = old_session.session_key
    response = client.post(
        reverse("signup"),
        signup_data(
            email="customer@account-check.ir",
            is_staff="true",
            is_superuser="true",
            is_active="false",
            groups="1",
            user_permissions="1",
            next="https://outside.ir/",
        ),
    )
    assert response.status_code == 302 and response.url == reverse("account")
    user = django_user_model.objects.get(username="ordinary-customer")
    assert user.email == "customer@account-check.ir" and user.check_password(PASSWORD)
    assert user.is_active and not user.is_staff and not user.is_superuser
    assert not user.groups.exists() and not user.user_permissions.exists()
    assert client.session[SESSION_KEY] == str(user.pk)
    assert client.session.session_key != old_key
    assert client.session["catalog_preference"] == "phone"
    assert client.get(reverse("operations")).status_code == 403
    assert client.get(reverse("site_suggestions")).status_code == 403


def test_signup_email_is_optional(client, django_user_model):
    assert client.post(reverse("signup"), signup_data()).status_code == 302
    assert django_user_model.objects.get().email == ""


@pytest.mark.parametrize(
    "changes",
    [
        {"username": "invalid username"},
        {"username": ""},
        {"email": "not-an-email"},
        {"password2": "different-password"},
        {"password1": "12345678", "password2": "12345678"},
        {"password1": "abc", "password2": "abc"},
    ],
)
def test_invalid_signup_preserves_username_without_creating_user_or_echoing_password(
    client,
    django_user_model,
    changes,
):
    data = signup_data(**changes)
    response = client.post(reverse("signup"), data)
    assert response.status_code == 400
    assert response.context["form"].errors
    assert not django_user_model.objects.exists()
    assert SESSION_KEY not in client.session
    assert response.context["form"]["username"].value() == data["username"]
    assert b'value="A6!kH72rZ-planet"' not in response.content


@pytest.mark.parametrize("username", ["AlreadyTaken", "alreadytaken", "ALREADYTAKEN"])
def test_signup_rejects_case_variants_of_existing_username(client, django_user_model, username):
    existing = django_user_model.objects.create_user("AlreadyTaken", password=PASSWORD)
    response = client.post(reverse("signup"), signup_data(username=username))
    assert response.status_code == 400
    assert "username" in response.context["form"].errors
    assert django_user_model.objects.count() == 1
    existing.refresh_from_db()
    assert existing.username == "AlreadyTaken"


def test_concurrent_duplicate_is_a_form_error_and_does_not_log_in(
    client, django_user_model, monkeypatch
):
    monkeypatch.setattr(
        UserRegistrationForm, "save", Mock(side_effect=IntegrityError("private database detail"))
    )
    response = client.post(reverse("signup"), signup_data())
    assert response.status_code == 400
    assert "username" in response.context["form"].errors
    assert b"private database detail" not in response.content
    assert not django_user_model.objects.exists()
    assert SESSION_KEY not in client.session


def test_registration_form_forces_privileges_false_on_unsaved_instance():
    form = UserRegistrationForm(signup_data())
    assert form.is_valid(), form.errors
    form.instance.is_staff = form.instance.is_superuser = True
    user = form.save(commit=False)
    assert not user.is_staff and not user.is_superuser and user.pk is None
    assert user.check_password(PASSWORD)


def test_authenticated_signup_does_not_create_second_account(client, ordinary, django_user_model):
    client.force_login(ordinary)
    response = client.post(reverse("signup"), signup_data())
    assert response.status_code == 302 and response.url == reverse("account")
    assert django_user_model.objects.count() == 1


def test_signup_csrf_required_and_valid_token_works(django_user_model):
    browser = Client(enforce_csrf_checks=True)
    assert browser.post(reverse("signup"), signup_data()).status_code == 403
    assert not django_user_model.objects.exists()
    assert browser.get(reverse("signup")).status_code == 200
    response = browser.post(
        reverse("signup"), signup_data(csrfmiddlewaretoken=browser.cookies["csrftoken"].value)
    )
    assert response.status_code == 302 and response.url == reverse("account")


def test_signup_marks_passwords_sensitive_on_unexpected_errors(monkeypatch):
    request = RequestFactory().post(reverse("signup"), signup_data())
    request._dont_enforce_csrf_checks = True
    from django.contrib.auth.models import AnonymousUser

    request.user = AnonymousUser()
    monkeypatch.setattr(UserRegistrationForm, "save", Mock(side_effect=PermissionDenied))
    with pytest.raises(PermissionDenied):
        signup(request)
    assert set(request.sensitive_post_parameters) == {"password1", "password2"}


@pytest.mark.parametrize("staff,target", [(False, "account"), (True, "operations")])
def test_login_default_redirect_matches_role(client, django_user_model, staff, target):
    user = django_user_model.objects.create_user("role-user", password=PASSWORD, is_staff=staff)
    response = client.post(reverse("login"), {"username": user.username, "password": PASSWORD})
    assert response.status_code == 302 and response.url == reverse(target)
    assert client.session[SESSION_KEY] == str(user.pk)


@pytest.mark.parametrize(
    "next_url",
    [
        "https://outside.ir/",
        "//outside.ir/",
        "https://testserver.evil.ir/",
        "javascript:alert(1)",
    ],
)
def test_ordinary_login_rejects_external_redirect(client, ordinary, next_url):
    response = client.post(
        reverse("login"), {"username": ordinary.username, "password": PASSWORD, "next": next_url}
    )
    assert response.status_code == 302 and response.url == reverse("account")


def test_ordinary_login_honors_safe_next_without_granting_staff_access(client, ordinary):
    response = client.post(
        reverse("login"),
        {"username": ordinary.username, "password": PASSWORD, "next": reverse("site_suggest")},
    )
    assert response.status_code == 302 and response.url == reverse("site_suggest")
    assert client.get(reverse("operations")).status_code == 403
    assert client.get(reverse("admin:index")).status_code == 302


@pytest.mark.parametrize("staff", [False, True])
def test_inactive_accounts_cannot_log_in(client, django_user_model, staff):
    user = django_user_model.objects.create_user(
        "inactive", password=PASSWORD, is_active=False, is_staff=staff
    )
    response = client.post(reverse("login"), {"username": user.username, "password": PASSWORD})
    assert response.status_code == 200 and response.context["form"].errors
    assert SESSION_KEY not in client.session


def test_login_csrf_protection_remains_for_ordinary_users(ordinary):
    browser = Client(enforce_csrf_checks=True)
    credentials = {"username": ordinary.username, "password": PASSWORD}
    assert browser.post(reverse("login"), credentials).status_code == 403
    browser.get(reverse("login"))
    response = browser.post(
        reverse("login"), credentials | {"csrfmiddlewaretoken": browser.cookies["csrftoken"].value}
    )
    assert response.status_code == 302 and response.url == reverse("account")


def test_account_requires_login_and_rejects_writes(client, ordinary):
    assert client.get(reverse("account")).status_code == 302
    client.force_login(ordinary)
    assert client.post(reverse("account"), {"is_staff": "true"}).status_code == 405
    response = client.get(reverse("account"))
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]


def test_account_only_exposes_latest_twenty_own_safe_summaries(client, ordinary, django_user_model):
    other = django_user_model.objects.create_user("another-user")
    for index in range(22):
        SiteSuggestion.objects.create(
            name=f"Own suggestion {index}",
            url=f"https://own{index}.ir/",
            origin=f"https://own{index}.ir",
            domain_key=f"own{index}.ir",
            submitted_by=ordinary,
            notes="private submitted note",
            review_note="private review note",
        )
    SiteSuggestion.objects.create(
        name="Other private suggestion",
        url="https://other.ir/",
        origin="https://other.ir",
        domain_key="other.ir",
        submitted_by=other,
    )
    store = Store.objects.create(name="approved", slug="approved")
    source = Source.objects.create(store=store, key="approved")
    own_latest = SiteSuggestion.objects.filter(submitted_by=ordinary).first()
    SiteSuggestion.objects.filter(pk=own_latest.pk).update(
        status="approved", reviewed_at=timezone.now(), source=source
    )
    client.force_login(ordinary)
    response = client.get(reverse("account"))
    assert response.status_code == 200
    assert response.context["suggestion_count"] == 22
    suggestions = response.context["suggestions"]
    assert len(suggestions) == 20
    assert suggestions[0]["id"] == own_latest.pk
    assert suggestions[0]["status"] == "approved"
    assert all(
        set(item) == {"id", "name", "domain_key", "status", "status_label", "submitted_at"}
        for item in suggestions
    )
    assert b"Other private suggestion" not in response.content
    assert b"private submitted note" not in response.content
    assert b"private review note" not in response.content


def test_ordinary_password_change_uses_old_password_and_preserves_current_session(client, ordinary):
    client.force_login(ordinary)
    other_browser = Client()
    other_browser.force_login(ordinary)
    old_session_hash = client.session[HASH_SESSION_KEY]
    new_password = "R9!year-sunset-Q31"
    bad = client.post(
        reverse("password_change"),
        {
            "old_password": "wrong",
            "new_password1": new_password,
            "new_password2": new_password,
        },
    )
    assert bad.status_code == 200 and bad.context["form"].errors
    response = client.post(
        reverse("password_change"),
        {
            "old_password": PASSWORD,
            "new_password1": new_password,
            "new_password2": new_password,
        },
    )
    assert response.status_code == 302 and response.url == reverse("password_change_done")
    ordinary.refresh_from_db()
    assert ordinary.check_password(new_password)
    assert client.get(reverse("account")).status_code == 200
    assert client.session[HASH_SESSION_KEY] != old_session_hash
    assert other_browser.get(reverse("account")).status_code == 302


def test_password_change_requires_csrf_for_ordinary_accounts(ordinary):
    browser = Client(enforce_csrf_checks=True)
    browser.force_login(ordinary)
    values = {
        "old_password": PASSWORD,
        "new_password1": "W9!galaxy-tree-173",
        "new_password2": "W9!galaxy-tree-173",
    }
    assert browser.post(reverse("password_change"), values).status_code == 403
    ordinary.refresh_from_db()
    assert ordinary.check_password(PASSWORD)
    browser.get(reverse("password_change"))
    response = browser.post(
        reverse("password_change"),
        values | {"csrfmiddlewaretoken": browser.cookies["csrftoken"].value},
    )
    assert response.status_code == 302 and response.url == reverse("password_change_done")


def test_logout_ends_ordinary_session_and_protected_account_access(client, ordinary):
    client.force_login(ordinary)
    assert client.get(reverse("logout")).status_code == 405
    assert client.post(reverse("logout")).status_code == 302
    assert SESSION_KEY not in client.session
    assert client.get(reverse("account")).status_code == 302
