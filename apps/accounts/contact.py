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

from datetime import timedelta

from django.conf import settings
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _
from rest_framework import status

from apps.audit.masking import mask_email
from apps.audit.services import record
from grama.exceptions import ApiError

from .models import User, canonical_email, normalize_login


def not_confirmed_q() -> Q:
    """Users whose contact details are still required (User.contact_required, in SQL): no email, no mobile
    number, or an email not confirmed yet."""
    return Q(email__isnull=True) | Q(mobile__isnull=True) | Q(email_verified_at__isnull=True)


def contact_details_filter(queryset, params):
    """?contact_details=not_confirmed|confirmed on the officials' lists (Users, Officials' wallets)."""
    value = (params.get("contact_details") or "").strip().lower()
    if not value:
        return queryset
    if value == "not_confirmed":
        return queryset.filter(not_confirmed_q())
    if value == "confirmed":
        return queryset.exclude(not_confirmed_q())
    message = _("Choose not_confirmed or confirmed.")
    raise ApiError("validation_error", message, fields={"contact_details": [message]})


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
    """POST /me/contact/: email a CONFIRM_EMAIL code to `email`. Returns the CodeSent. Works only while the
    details are required (OQ2).

    Nothing is saved on the official yet: the email, the number and the phone wait on the code's row and are
    saved by confirm(). So a mistyped number never holds a real person's number (testing round, 2026-12-11):
    the official types it again, and an unfinished try holds nothing."""
    from apps.citizens import codes
    from apps.citizens.models import VerificationCode
    from apps.citizens.services import hash_android_id

    if not user.contact_required:
        raise _not_required()
    email, mobile = clean_email(email), clean_mobile(mobile)
    check_free(email=email, mobile=mobile, exclude=user)
    return codes.send_code(
        purpose=VerificationCode.Purpose.CONFIRM_EMAIL,
        to_email=email,
        email_key=canonical_email(email),
        language=user.preferred_language,
        name=user.name,
        official=user,
        android_id_hash=hash_android_id(android_id) or user.wallet_android_id_hash,
        via=via,
        new_mobile=mobile,
    )


# --- The grace period (#19, 2026-12-12) ------------------------------------------------------------------------

def in_grace(user: User) -> bool:
    """True while an official with the email step still to do may keep working. The grace starts the first time
    the server sees them so (saved, so it never restarts by itself); OFFICIAL_CONTACT_GRACE_DAYS 0 gives none."""
    days = settings.OFFICIAL_CONTACT_GRACE_DAYS
    if not days:
        return False
    if user.contact_due_at is None:
        User.objects.filter(pk=user.pk, contact_due_at__isnull=True).update(contact_due_at=timezone.now() + timedelta(days=days))
        user.contact_due_at = User.objects.filter(pk=user.pk).values_list("contact_due_at", flat=True).first()
    return user.contact_due_at is not None and timezone.now() < user.contact_due_at


def restart_grace(user: User) -> None:
    """An admin changed the official's email or mobile: a new grace period to confirm them."""
    days = settings.OFFICIAL_CONTACT_GRACE_DAYS
    due = timezone.now() + timedelta(days=days) if days else None
    User.objects.filter(pk=user.pk).update(contact_due_at=due)
    user.contact_due_at = due


def contact_due_at(user: User):
    """Me.contact_due_at: the grace's end while the step is still to do, else None."""
    if not user.contact_required or not settings.OFFICIAL_CONTACT_GRACE_DAYS:
        return None
    return user.contact_due_at


def expire_codes(user: User) -> None:
    """An admin changed the official's email or number: a code sent before that confirms nothing."""
    from apps.citizens.models import VerificationCode

    VerificationCode.objects.filter(
        official=user, purpose=VerificationCode.Purpose.CONFIRM_EMAIL, consumed_at__isnull=True
    ).update(expires_at=timezone.now(), new_email="", new_email_key="", new_mobile="")


# --- The phone before the wallet (#23, 2026-12-12; known-gap-console-confirmation.md, section 4) -------------

def is_distributor(user: User) -> bool:
    """An active assignment whose group grants bills.make_recharge (only the Distributor group: the permission, not
    the group's name, decides)."""
    from .models import RoleAssignment

    return RoleAssignment.objects.filter(
        user=user, is_active=True,
        group__permissions__content_type__app_label="bills", group__permissions__codename="make_recharge",
    ).exists()


def wallet_needs_app(user: User) -> bool:
    """Confirmed, but the server has no phone ID for the same-phone rule yet (confirmed in the console or on an
    iPhone): the wallet and the referral code stay closed until the Android app sends it. Not for a Distributor,
    whose wallet opens when the role is given (BVTGC-232)."""
    return not user.contact_required and not user.wallet_android_id_hash and not is_distributor(user)


def wallet_open(user: User) -> bool:
    """An official's wallet and referral code work: details confirmed and the phone ID recorded. A Distributor's
    from the moment the role is given (owner, 2026-12-17, BVTGC-232); their referrals made before the phone ID is
    known wait for it (apps.wallet.services.phone_now_known)."""
    if not user.referral_code:
        return False
    if not user.contact_required and user.wallet_android_id_hash:
        return True
    return is_distributor(user)


def open_distributor_wallet(user: User, *, actor, via: str) -> None:
    """The Distributor role was given: the referral code and the wallet now, without waiting for the email step or
    the phone ID (BVTGC-232). Inside the caller's transaction; a second role changes nothing."""
    from apps.citizens.services_account import new_referral_code
    from apps.wallet.models import Wallet
    from apps.wallet.services import ensure_wallet

    new_code = not user.referral_code
    if new_code:
        user.referral_code = new_referral_code()
        User.objects.filter(pk=user.pk).update(referral_code=user.referral_code)
    had_wallet = Wallet.objects.filter(holder=user).exists()
    ensure_wallet(user)
    if new_code or not had_wallet:
        record("wallet.opened", actor=actor, target=user, target_label=user.name, via=via, data={"by": "role"})


def wallet_closed() -> ApiError:
    return ApiError(
        "wallet_needs_app",
        _("Open the Grama Connect app on your Android phone once to open your wallet."),
        status=status.HTTP_403_FORBIDDEN,
    )


def record_phone(user: User, android_id: str, *, via: str = "app") -> User:
    """POST /me/device-id/: keep the phone's ID as a keyed hash, replacing the one from another phone. Once the
    details are confirmed too, the wallet opens."""
    from apps.citizens.services import hash_android_id
    from apps.wallet.services import ensure_wallet

    digest = hash_android_id(android_id)
    if not digest:
        raise _validation("android_id", _("Send the phone's ID."))
    if digest == user.wallet_android_id_hash:
        return user
    with transaction.atomic():
        first = not user.wallet_android_id_hash
        User.objects.filter(pk=user.pk).update(wallet_android_id_hash=digest)
        user.refresh_from_db()
        if wallet_open(user):
            ensure_wallet(user)
        record("user.phone_recorded", actor=user, target=user, target_label=user.name, via=via, data={"first": first})
        if first:
            from apps.wallet.services import phone_now_known

            phone_now_known(user)  # referrals that waited for this phone (a Distributor's, BVTGC-232)
    return user


def confirm(user: User, code: str, *, via: str = "app") -> User:
    """POST /me/contact/verify/: the right code saves the email and the number from start(), confirms the
    email, and opens the wallet and the referral code."""
    from apps.citizens import codes
    from apps.citizens.models import VerificationCode
    from apps.citizens.services_account import new_referral_code
    from apps.wallet.services import ensure_wallet

    if not user.contact_required:
        raise _not_required()
    row = codes.check_code(purpose=VerificationCode.Purpose.CONFIRM_EMAIL, code=code, official=user)
    if not (row.new_email and row.new_mobile):
        raise codes.expired_error()  # cleared by an admin's change, or sent before this release: ask for a new one
    email, mobile = row.new_email, row.new_mobile
    check_free(email=email, mobile=mobile, exclude=user)  # someone may have taken them since the code went out
    try:
        with transaction.atomic():
            if not codes.consume(row):
                raise codes.expired_error()
            now = timezone.now()
            fields = {
                "email": email, "email_key": canonical_email(email), "mobile": mobile, "email_verified_at": now,
                "contact_due_at": None,  # confirmed: a later admin change starts a new grace (#19)
            }
            first_phone = bool(row.android_id_hash) and not user.wallet_android_id_hash
            if row.android_id_hash:
                fields["wallet_android_id_hash"] = row.android_id_hash
            if not user.referral_code:
                fields["referral_code"] = new_referral_code()
            VerificationCode.objects.filter(pk=row.pk).update(new_email="", new_email_key="", new_mobile="")
            User.objects.filter(pk=user.pk).update(**fields)
            user.refresh_from_db()
            if wallet_open(user):  # confirmed in the console: the wallet waits for the app's phone ID (#23)
                ensure_wallet(user)
            if first_phone:
                from apps.wallet.services import phone_now_known

                phone_now_known(user)  # referrals that waited for this phone (a Distributor's, BVTGC-232)
            record(
                "user.contact_confirmed", actor=user, target=user, target_label=user.name, via=via,
                data={"email": mask_email(user.email), "mobile": (user.mobile or "")[-4:]},
            )
    except IntegrityError:
        user.refresh_from_db()
        check_free(email=email, mobile=mobile, exclude=user)  # taken at the same instant: 409
        raise
    return user
