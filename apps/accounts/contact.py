"""Officials' email and mobile number, and the confirmation code (official wallet, lead's decision of 2026-12-10;
docs/features/official-wallet/requirements.md, OW1, OW2, OQ1, OQ2, OQ4; contract section 3, "Contact details").

Every official needs an email and a mobile number, each unique among officials and citizen accounts, and an
email confirmed with a 6-digit code. While they are missing or unconfirmed, the next-login check
(authentication.check_contact) closes every other endpoint. POST /me/contact/ saves them and emails the code;
POST /me/contact/verify/ confirms the email and opens the official's wallet and referral code.

Only an admin changes them afterwards (OQ2): the official's own endpoints work only while the details are
required. An admin's new email is unconfirmed again (User.save), so the official confirms it at the next
request. Only this code is emailed to officials; their login and passwords are unchanged (OQ4).
"""

from __future__ import annotations

from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from rest_framework import status

from apps.audit.masking import mask_email
from apps.audit.services import record
from grama.exceptions import ApiError

from .models import User, canonical_email, normalize_login


def duplicate(message, field: str) -> ApiError:
    return ApiError("duplicate", message, status=status.HTTP_409_CONFLICT, fields={field: [message]})


def check_free(*, email: str | None = None, mobile: str | None = None, exclude=None) -> None:
    """409 duplicate when another official, or a citizen account (OQ1), has the email or the mobile number."""
    from apps.citizens.models import CitizenAccount
    from apps.citizens.services_account import hash_mobile

    others = User.objects.exclude(pk=exclude.pk) if exclude is not None else User.objects.all()
    if mobile:
        if others.filter(mobile=mobile).exists():
            raise duplicate(_("This mobile number already belongs to an official."), "mobile")
        if CitizenAccount.objects.filter(mobile_hash=hash_mobile(mobile)).exists():
            raise duplicate(_("This mobile number belongs to a citizen's wallet account."), "mobile")
    if email:
        key = canonical_email(email)
        if others.filter(email_key=key).exists():
            raise duplicate(_("This email already belongs to an official."), "email")
        if CitizenAccount.objects.filter(email_key=key).exists():
            raise duplicate(_("This email belongs to a citizen's wallet account."), "email")


def _validation(field: str, message) -> ApiError:
    return ApiError("validation_error", message, fields={field: [message]})


def clean_email(value) -> str:
    email = normalize_login(value)
    if not email:
        raise _validation("email", _("Enter an email address."))
    try:
        validate_email(email)
    except ValidationError:
        raise _validation("email", _("Enter a valid email address.")) from None
    return email


def clean_mobile(value) -> str:
    from apps.citizens.services_account import clean_mobile as citizens_clean_mobile

    if not (value or "").strip():
        raise _validation("mobile", _("Enter a mobile number."))
    return citizens_clean_mobile(value)


def _not_required() -> ApiError:
    return ApiError(
        "invalid_transition",
        _("Your email and mobile number are confirmed. To change them, ask your admin."),
        status=status.HTTP_409_CONFLICT,
    )


def start(user: User, *, email: str, mobile: str, android_id: str = "", via: str = "app"):
    """POST /me/contact/: save the number (and the email, unconfirmed) and email a CONFIRM_EMAIL code. Returns
    the CodeSent. Works only while the details are required (OQ2)."""
    from apps.citizens import codes
    from apps.citizens.models import VerificationCode
    from apps.citizens.services import hash_android_id

    if not user.contact_required:
        raise _not_required()
    email, mobile = clean_email(email), clean_mobile(mobile)
    check_free(email=email, mobile=mobile, exclude=user)
    try:
        with transaction.atomic():
            user.email, user.mobile = email, mobile
            phone = hash_android_id(android_id)
            if phone:
                user.wallet_android_id_hash = phone
            user.save(update_fields=["email", "mobile", "wallet_android_id_hash", "updated_at"])
    except IntegrityError:
        check_free(email=email, mobile=mobile, exclude=user)  # another request took it meanwhile: 409
        raise
    return codes.send_code(
        purpose=VerificationCode.Purpose.CONFIRM_EMAIL,
        to_email=user.email,
        email_key=user.email_key,
        language=user.preferred_language,
        name=user.name,
        official=user,
        android_id_hash=user.wallet_android_id_hash,
        via=via,
    )


def confirm(user: User, code: str, *, via: str = "app") -> User:
    """POST /me/contact/verify/: the right code confirms the email; the wallet and the referral code open."""
    from apps.citizens import codes
    from apps.citizens.models import VerificationCode
    from apps.citizens.services_account import new_referral_code
    from apps.wallet.services import ensure_wallet

    if not user.contact_required:
        raise _not_required()
    row = codes.check_code(purpose=VerificationCode.Purpose.CONFIRM_EMAIL, code=code, official=user)
    if row.email_key != user.email_key or not user.mobile:
        raise codes.expired_error()  # the email changed after the code went out: ask for a new one
    with transaction.atomic():
        if not codes.consume(row):
            raise codes.expired_error()
        now = timezone.now()
        fields = {"email_verified_at": now}
        if not user.referral_code:
            fields["referral_code"] = new_referral_code()
        User.objects.filter(pk=user.pk).update(**fields)
        user.refresh_from_db()
        ensure_wallet(user)
        record(
            "user.contact_confirmed", actor=user, target=user, target_label=user.name, via=via,
            data={"email": mask_email(user.email), "mobile": (user.mobile or "")[-4:]},
        )
    return user
