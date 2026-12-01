from datetime import timedelta
from unittest.mock import Mock

import pytest
import requests
from django.contrib.auth import BACKEND_SESSION_KEY, SESSION_KEY, get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from web import sms, sms_login
from web.models import SmsIdentity, SmsLoginChallenge, SmsSendQuota

pytestmark = pytest.mark.django_db
PHONE = "+989123456789"
CODE = "048216"


@pytest.fixture
def sender(settings, monkeypatch):
    settings.SMS_LOGIN_ENABLED = True
    settings.SMS_LOGIN_DAILY_LIMIT = 200
    settings.KAVENEGAR_API_KEY = "fake-key"
    settings.KAVENEGAR_OTP_TEMPLATE = "didar-otp"
    send = Mock()
    monkeypatch.setattr(sms_login, "send_login_code", send)
    monkeypatch.setattr(sms_login.secrets, "randbelow", lambda _upper: int(CODE))
    return send


def begin(client, phone=PHONE, **data):
    return client.post(reverse("sms_login"), {"phone": phone, **data}, secure=True)


def verify(client, code=CODE):
    return client.post(reverse("sms_verify"), {"code": code}, secure=True)


def test_sms_is_listed_only_when_configured_and_secure(client, sender, settings):
    login_url = reverse("login")
    sms_url = reverse("sms_login")
    assert sms_url in client.get(login_url, secure=True).content.decode()
    assert sms_url not in client.get(login_url).content.decode()
    assert client.post(sms_url, {"phone": PHONE}).status_code == 404
    settings.KAVENEGAR_API_KEY = ""
    assert begin(client).status_code == 404
    sender.assert_not_called()


def test_sms_creates_account_and_logs_back_into_same_user(client, sender):
    destination = reverse("site_suggest")
    response = begin(client, "۰۹۱۲-۳۴۵-۶۷۸۹", next=destination)
    assert response.status_code == 302 and response.url == reverse("sms_verify")
    sender.assert_called_once_with(PHONE, CODE)
    assert not get_user_model().objects.exists()
    assert SmsLoginChallenge.objects.get().code_digest != CODE
    assert b"09123456789" not in client.get(reverse("sms_verify"), secure=True).content

    response = verify(client, "۰۴۸۲۱۶")
    assert response.status_code == 302 and response.url == destination
    identity = SmsIdentity.objects.get(phone=PHONE)
    user = identity.user
    assert client.session[SESSION_KEY] == str(user.pk)
    assert client.session[BACKEND_SESSION_KEY] == "web.auth_backends.SmsSessionBackend"
    assert not user.has_usable_password() and not user.is_staff and not user.is_superuser
    assert not SmsLoginChallenge.objects.get().code_digest
    assert client.get(reverse("account"), secure=True).status_code == 200

    client.post(reverse("logout"), secure=True)
    SmsLoginChallenge.objects.update(requested_at=timezone.now() - timedelta(minutes=2))
    assert begin(client, "00989123456789").status_code == 302
    assert verify(client).url == reverse("account")
    assert client.session[SESSION_KEY] == str(user.pk)
    assert get_user_model().objects.count() == 1


def test_send_cooldown_and_challenge_binding_to_browser(client, sender):
    other = Client()
    assert begin(client).status_code == 302
    assert verify(other).url == reverse("sms_login")
    assert begin(other, "09123456789").status_code == 429
    assert SmsSendQuota.objects.get(pk="global").count == 1
    sender.assert_called_once()
    SmsLoginChallenge.objects.update(requested_at=timezone.now() - timedelta(minutes=2))
    assert begin(other).status_code == 302
    assert verify(client).status_code == 400
    assert verify(other).status_code == 302


def test_verification_limits_attempts_and_does_not_echo_code(client, sender):
    assert begin(client).status_code == 302
    for _ in range(sms_login.MAX_ATTEMPTS):
        response = verify(client, "123456")
        assert response.status_code == 400
        assert b'value="123456"' not in response.content
        assert "no-store" in response["Cache-Control"]
    assert verify(client).status_code == 400
    assert not SmsIdentity.objects.exists()


def test_expired_code_and_already_consumed_code_are_rejected(client, sender):
    assert begin(client).status_code == 302
    challenge = client.session["sms_login_challenge"]
    SmsLoginChallenge.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    assert verify(client).status_code == 400
    assert not SmsIdentity.objects.exists()
    SmsLoginChallenge.objects.update(expires_at=timezone.now() + timedelta(minutes=1))
    assert verify(client).status_code == 302
    assert sms_login.verify_login_code(PHONE, challenge["nonce"], CODE) is None


def test_csrf_validation_and_safe_return_url(sender):
    client = Client(enforce_csrf_checks=True)
    assert begin(client).status_code == 403
    sender.assert_not_called()
    assert client.get(reverse("sms_login"), secure=True).status_code == 200
    token = client.cookies["csrftoken"].value
    response = client.post(
        reverse("sms_login"),
        {"phone": PHONE, "next": "https://elsewhere.example/", "csrfmiddlewaretoken": token},
        secure=True,
        HTTP_ORIGIN="https://testserver",
    )
    assert response.status_code == 302
    assert verify(client).status_code == 403
    response = client.post(
        reverse("sms_verify"),
        {"code": CODE, "csrfmiddlewaretoken": token},
        secure=True,
        HTTP_ORIGIN="https://testserver",
    )
    assert response.url == reverse("account")


def test_provider_failure_consumes_quota_and_cannot_create_account(client, sender, settings):
    settings.SMS_LOGIN_DAILY_LIMIT = 1
    sender.side_effect = sms.SmsDeliveryError("private provider detail")
    response = begin(client)
    assert response.status_code == 503
    assert b"private provider detail" not in response.content
    assert not SmsLoginChallenge.objects.get().code_digest
    assert verify(client).url == reverse("sms_login")
    assert begin(client, "+989131234567").status_code == 429
    sender.assert_called_once()
    assert not SmsIdentity.objects.exists()


@pytest.mark.parametrize("flag,value", [("is_staff", True), ("is_active", False)])
def test_sms_never_restores_a_staff_or_inactive_session(client, sender, flag, value):
    assert begin(client).status_code == 302
    assert verify(client).status_code == 302
    user = SmsIdentity.objects.get().user
    setattr(user, flag, value)
    user.save(update_fields=[flag])
    assert client.get(reverse("account"), secure=True).status_code == 302
    other = Client()
    SmsLoginChallenge.objects.update(requested_at=timezone.now() - timedelta(minutes=2))
    assert begin(other).status_code == 302
    assert verify(other).status_code == 400
    assert get_user_model().objects.count() == 1


def test_kavenegar_uses_sms_template_and_hides_provider_errors(monkeypatch, settings):
    settings.KAVENEGAR_API_KEY = "fake-key"
    settings.KAVENEGAR_OTP_TEMPLATE = "didar-otp"
    response = Mock(status_code=200)
    response.json.return_value = {"return": {"status": 200}}
    post = Mock(return_value=response)
    monkeypatch.setattr(sms.requests, "post", post)
    sms.send_login_code(PHONE, CODE)
    post.assert_called_once_with(
        "https://api.kavenegar.com/v1/fake-key/verify/lookup.json",
        data={"receptor": "09123456789", "token": CODE, "template": "didar-otp", "type": "sms"},
        timeout=(3, 5),
        allow_redirects=False,
    )
    post.side_effect = requests.Timeout("fake-key and private recipient")
    with pytest.raises(sms.SmsDeliveryError) as error:
        sms.send_login_code(PHONE, CODE)
    assert "fake-key" not in str(error.value)
    assert error.value.__context__ is None
