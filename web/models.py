from django.conf import settings
from django.db import models


class SmsIdentity(models.Model):
    phone = models.CharField(max_length=13, primary_key=True)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sms_identity"
    )


class SmsLoginChallenge(models.Model):
    phone_key = models.CharField(max_length=64, primary_key=True)
    nonce = models.UUIDField()
    code_digest = models.CharField(max_length=64, blank=True)
    requested_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)


class SmsSendQuota(models.Model):
    key = models.CharField(max_length=72, primary_key=True)
    window_end = models.DateTimeField(db_index=True)
    count = models.PositiveIntegerField(default=0)
