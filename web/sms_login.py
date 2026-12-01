import secrets
from datetime import timedelta
from ipaddress import ip_address
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac

from web.auth_backends import can_sign_in_by_sms
from web.models import SmsIdentity, SmsLoginChallenge, SmsSendQuota
from web.sms import SmsDeliveryError, send_login_code

CODE_LIFETIME = timedelta(minutes=5)
RESEND_DELAY = timedelta(minutes=1)
MAX_ATTEMPTS = 5


class SmsRateLimited(Exception):
    pass


def _digest(purpose, value):
    return salted_hmac(f"web.sms-login.{purpose}", value, algorithm="sha256").hexdigest()


def _charge(key, limit, duration, now):
    quota, created = SmsSendQuota.objects.select_for_update().get_or_create(
        key=key, defaults={"window_end": now + duration}
    )
    renewed = not created and quota.window_end <= now
    if renewed:
        quota.count = 0
        quota.window_end = now + duration
    if quota.count >= limit:
        raise SmsRateLimited
    quota.count += 1
    quota.save(update_fields=["count", "window_end"])
    return renewed


def issue_login_code(phone, remote_addr):
    """Reserve one send before contacting the provider, including failed sends."""
    phone_key = _digest("phone", phone)
    try:
        client = str(ip_address(remote_addr))
    except ValueError:
        client = "unknown"
    nonce = uuid4()
    code = f"{secrets.randbelow(1_000_000):06d}"
    with transaction.atomic():
        now = timezone.now()
        day = timedelta(days=1)
        new_day = _charge("global", settings.SMS_LOGIN_DAILY_LIMIT, day, now)
        _charge("ip:" + _digest("ip", client), 30, timedelta(hours=1), now)
        _charge("phone:" + phone_key, 5, timedelta(hours=1), now)
        challenge = SmsLoginChallenge.objects.select_for_update().filter(pk=phone_key).first()
        if challenge and now - challenge.requested_at < RESEND_DELAY:
            raise SmsRateLimited
        SmsLoginChallenge.objects.update_or_create(
            pk=phone_key,
            defaults={
                "nonce": nonce,
                "code_digest": _digest("code", f"{nonce}:{phone}:{code}"),
                "requested_at": now,
                "expires_at": now + CODE_LIFETIME,
                "attempts": 0,
            },
        )
        if new_day:
            SmsLoginChallenge.objects.filter(expires_at__lt=now - day).delete()
            SmsSendQuota.objects.filter(window_end__lt=now - day).delete()
    try:
        send_login_code(phone, code)
    except SmsDeliveryError:
        SmsLoginChallenge.objects.filter(pk=phone_key, nonce=nonce).update(code_digest="")
        raise
    return str(nonce)


@transaction.atomic
def verify_login_code(phone, nonce, code):
    challenge = (
        SmsLoginChallenge.objects.select_for_update()
        .filter(pk=_digest("phone", phone), nonce=nonce)
        .first()
    )
    if (
        not challenge
        or not challenge.code_digest
        or challenge.expires_at <= timezone.now()
        or challenge.attempts >= MAX_ATTEMPTS
    ):
        return None
    challenge.attempts += 1
    if not constant_time_compare(challenge.code_digest, _digest("code", f"{nonce}:{phone}:{code}")):
        challenge.save(update_fields=["attempts"])
        return None
    challenge.code_digest = ""
    challenge.save(update_fields=["code_digest", "attempts"])

    identity = SmsIdentity.objects.select_related("user").filter(pk=phone).first()
    if identity:
        user = identity.user
        return user if can_sign_in_by_sms(user) else None
    user = get_user_model().objects.create_user(username=f"mobile_{uuid4().hex}")
    SmsIdentity.objects.create(phone=phone, user=user)
    return user
