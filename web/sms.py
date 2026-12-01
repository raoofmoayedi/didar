from urllib.parse import quote

import requests
from django.conf import settings


class SmsDeliveryError(Exception):
    pass


def sms_login_available(request):
    return bool(
        request.is_secure()
        and settings.SMS_LOGIN_ENABLED
        and settings.SMS_LOGIN_DAILY_LIMIT > 0
        and settings.KAVENEGAR_API_KEY
        and settings.KAVENEGAR_OTP_TEMPLATE
    )


def send_login_code(phone, code):
    """Send the code through the configured Kavenegar verification template."""
    key = quote(settings.KAVENEGAR_API_KEY, safe="")
    try:
        response = requests.post(
            f"https://api.kavenegar.com/v1/{key}/verify/lookup.json",
            data={
                "receptor": "0" + phone.removeprefix("+98"),
                "token": code,
                "template": settings.KAVENEGAR_OTP_TEMPLATE,
                "type": "sms",
            },
            timeout=(3, 5),
            allow_redirects=False,
        )
        if response.status_code == 200 and response.json()["return"]["status"] == 200:
            return
    except (requests.RequestException, ValueError, KeyError, TypeError):
        # Provider exceptions can contain the endpoint key or recipient data.
        pass
    raise SmsDeliveryError("SMS provider did not accept the request")
