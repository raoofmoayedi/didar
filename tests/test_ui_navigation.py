import pytest
from bs4 import BeautifulSoup
from django.urls import reverse

pytestmark = pytest.mark.django_db


def test_footer_has_only_navigation_actions_and_clear_account_link(client):
    response = client.get(reverse("home"))
    assert response.status_code == 200
    page = BeautifulSoup(response.content, "html.parser")
    footer = page.select_one(".site-footer")
    assert "تاریخ مشاهده و شرایط هر پیشنهاد" not in footer.get_text()
    assert [link["href"] for link in footer.select(".footer-site-links a.button")] == [
        reverse("search"),
    ]
    assert not page.select_one(f'a[href="{reverse("site_suggest")}"]')
    assert page.select_one(".header-account-button")["href"] == reverse("login")


@pytest.mark.parametrize(("route", "alternate"), [("login", "signup"), ("signup", "login")])
def test_account_navigation_uses_clear_buttons(client, route, alternate):
    response = client.get(reverse(route))
    assert response.status_code == 200
    page = BeautifulSoup(response.content, "html.parser")
    assert page.select_one(".account-switch a.button")["href"] == reverse(alternate)
    assert page.select_one("a.back-link")["href"] == reverse("home")
    assert page.select_one('form button[type="submit"].button')
