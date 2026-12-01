from django.contrib.auth.backends import BaseBackend, ModelBackend


def can_sign_in_by_sms(user):
    return user is not None and user.is_active and not user.is_staff and not user.is_superuser


class SmsSessionBackend(BaseBackend):
    """An SMS session can only restore an active ordinary account."""

    def get_user(self, user_id):
        user = ModelBackend().get_user(user_id)
        return user if can_sign_in_by_sms(user) else None
