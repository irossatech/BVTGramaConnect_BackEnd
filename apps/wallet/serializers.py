"""The citizen's wallet history (docs/api-contract.md, section 21, WalletEntry; BVTGC-126)."""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from .models import Referral, WalletEntry
from .services import MAX_ADJUSTMENT, as_user, holder_card

#: Words for each reason, in the request's language. An adjustment or a Super Admin's rejection shows the
#: text they typed instead.
REASONS = {
    "same_phone": _("No reward: both accounts signed up on the same phone."),
    "welcome_limit": _("No welcome bonus: this phone or number already had one."),
    "no_device": _("No welcome bonus: the phone could not be recognised."),
    "not_active": _("Not confirmed: the new citizen did not use the app on enough days."),
    "monthly_limit": _("Not confirmed: the monthly limit of referrals was reached."),
    "blocked": _("Not confirmed: an account was blocked."),
    "referrer_blocked": _("Not confirmed: the account that sent the invite was blocked."),
    "referee_blocked": _("Not confirmed: the new citizen's account was blocked."),
    "deleted": _("Not confirmed: an account was deleted."),
    "rejected": _("Not confirmed by the Super Admin."),
}

#: Points for a post (BVTGC-254): the entry's `reason` holds the post's title, put into these words when shown.
POST_REASONS = {
    "post_reward": _("For your post: %(title)s"),
    "post_taken_down": _("Taken back, your post is no longer shown: %(title)s"),
}


def entry_reason(entry) -> str:
    """The words an entry shows, in the active language: a post's reason around its title, else the Super Admin's
    text, else the reason's own words. Empty when there are none."""
    words = POST_REASONS.get(entry.reason_key)
    if words is not None:
        return str(words) % {"title": entry.reason}
    if entry.reason:
        return entry.reason
    words = REASONS.get(entry.reason_key)
    return str(words) if words else ""


class _EntryList(serializers.ListSerializer):
    """A page of entries: the hold progress of every held referral on it, with one query (#21)."""

    def to_representation(self, data):
        from .services import hold_progress_many

        entries = list(data.all() if hasattr(data, "all") else data)
        held = {
            e.referral_id: e.referral for e in entries
            if e.status == WalletEntry.Status.HELD and e.referral_id is not None
        }
        self.context.setdefault("_hold_progress", {}).update(hold_progress_many(held.values()))
        return super().to_representation(entries)


class WalletEntrySerializer(serializers.ModelSerializer):
    reason = serializers.SerializerMethodField()
    release_at = serializers.SerializerMethodField()
    # #21 (2026-12-12): why a held referral entry still waits. Null on every other entry.
    active_days = serializers.SerializerMethodField()
    active_days_needed = serializers.SerializerMethodField()
    hold_key = serializers.SerializerMethodField()
    # BVTGC-217: a STAY_BONUS entry's step (its active days); null on every other entry.
    days = serializers.SerializerMethodField()

    class Meta:
        model = WalletEntry
        fields = [
            "id", "points", "kind", "status", "reason_key", "reason", "created_at", "decided_at", "release_at",
            "active_days", "active_days_needed", "hold_key", "days",
        ]
        list_serializer_class = _EntryList

    def _progress(self, entry) -> dict | None:
        """The referral's hold progress, once per referral and request (both sides' entries share it)."""
        if entry.status != WalletEntry.Status.HELD or entry.referral_id is None:
            return None
        from .services import hold_progress

        cache = self.context.setdefault("_hold_progress", {})
        if entry.referral_id not in cache:  # a single entry, not a page
            cache[entry.referral_id] = hold_progress(entry.referral)
        return cache[entry.referral_id]

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_active_days(self, entry):
        progress = self._progress(entry)
        return progress["active_days"] if progress else None

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_active_days_needed(self, entry):
        progress = self._progress(entry)
        return progress["active_days_needed"] if progress else None

    @extend_schema_field(serializers.ChoiceField(choices=["waiting_days", "waiting_active"], allow_null=True))
    def get_hold_key(self, entry):
        progress = self._progress(entry)
        return progress["hold_key"] if progress else None

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_days(self, entry):
        if entry.kind != WalletEntry.Kind.STAY_BONUS:
            return None
        from .stay_bonus import days_of

        return days_of(entry.reason_key)

    def get_reason(self, entry) -> str | None:
        return entry_reason(entry) or None

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_release_at(self, entry):
        """When a held entry is decided: its referral's end of hold (the hourly job decides within the hour after).
        Null when the entry is not on hold, or has no referral. Each row its own date (BVTGC-157): the summary's
        next_release_at is only the earliest of them. Callers select_related("referral")."""
        if entry.status != WalletEntry.Status.HELD or entry.referral_id is None:
            return None
        return serializers.DateTimeField().to_representation(entry.referral.confirm_after)


class _StayStep(serializers.Serializer):
    days = serializers.IntegerField()
    points = serializers.IntegerField()
    paid_at = serializers.DateTimeField(allow_null=True)


class _StayNext(serializers.Serializer):
    days = serializers.IntegerField()
    points = serializers.IntegerField()
    days_left = serializers.IntegerField()


class StayBonusSerializer(serializers.Serializer):
    """GET /wallet/'s "stay_bonus" (BVTGC-217): schema only; apps.wallet.stay_bonus.card builds it."""

    enabled = serializers.BooleanField(help_text="false: paused (switched off, wallet off or outside the pilot)")
    active_days = serializers.IntegerField()
    steps = _StayStep(many=True)
    next = _StayNext(allow_null=True, help_text="null after the last step")


class MyReferralSerializer(serializers.ModelSerializer):
    """#20 (2026-12-12): one of the inviter's own referrals. The friend only as a masked name: never their number,
    email or full name; null once their account is deleted."""

    friend = serializers.SerializerMethodField()
    started_at = serializers.DateTimeField(source="pending_at")
    release_at = serializers.SerializerMethodField()
    reason_key = serializers.SerializerMethodField()
    reason = serializers.SerializerMethodField()
    points = serializers.SerializerMethodField()
    active_days = serializers.SerializerMethodField()
    active_days_needed = serializers.SerializerMethodField()

    class Meta:
        model = Referral
        fields = [
            "id", "friend", "status", "started_at", "decided_at", "release_at", "active_days", "active_days_needed",
            "reason_key", "reason", "points",
        ]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_friend(self, referral):
        from .services import masked_name

        if referral.referee.deleted_at is not None:
            return None
        return masked_name(referral.referee.user.name)

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_release_at(self, referral):
        if referral.status != Referral.Status.PENDING:
            return None
        return serializers.DateTimeField().to_representation(referral.confirm_after)

    def _unpaid(self, referral):
        """The inviter's reward entry when it was not paid (CANCELLED), else None."""
        entry = self.context.get("_entries", {}).get(referral.pk)
        return entry if entry is not None and entry.status == WalletEntry.Status.CANCELLED else None

    def get_reason_key(self, referral) -> str:
        """The referral's reason; for a confirmed referral whose reward was not paid, the entry's (`same_phone`)."""
        if referral.status != Referral.Status.REJECTED:
            unpaid = self._unpaid(referral)
            return unpaid.reason_key if unpaid is not None else referral.reason_key
        return referral.reason_key

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_reason(self, referral):
        if referral.status != Referral.Status.REJECTED:
            unpaid = self._unpaid(referral)  # confirmed, but no reward: say why (Mohit's report of 2026-12-30)
            return (entry_reason(unpaid) or None) if unpaid is not None else None
        if referral.reason_key == "rejected" and referral.comment:
            return referral.comment
        words = REASONS.get(referral.reason_key)
        return str(words) if words else None

    def _progress(self, referral):
        if referral.status != Referral.Status.PENDING:
            return None
        return self.context.get("_progress", {}).get(referral.pk)

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_active_days(self, referral):
        progress = self._progress(referral)
        return progress["active_days"] if progress else None

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_active_days_needed(self, referral):
        progress = self._progress(referral)
        return progress["active_days_needed"] if progress else None

    def get_points(self, referral) -> int:
        """What the inviter earns or earned: their reward entry, 0 when that entry was not paid (CANCELLED: same
        phone, or a rejected referral), else the reward kept on the referral."""
        entry = self.context.get("_entries", {}).get(referral.pk)
        if entry is not None:
            return 0 if entry.status == WalletEntry.Status.CANCELLED else entry.points
        from .services import referral_reward

        return referral_reward(referral)


# --- The Super Admin (BVTGC-128) ---------------------------------------------------------------------------

def person(user) -> dict | None:
    return {"id": user.pk, "name": user.name} if user is not None else None


def party(holder) -> dict:
    """One side of a referral (a user, or the referee's citizen account): never the full number or email.
    `is_official` says whether it is an official's (official wallet, OFR-16)."""
    card = holder_card(as_user(holder))
    return {key: card[key] for key in ("id", "name", "mobile_last4", "referral_code", "is_official")}


class AdminWalletEntrySerializer(WalletEntrySerializer):
    """An entry in the Super Admin's view of one wallet: who made an adjustment, and its referral."""

    created_by = serializers.SerializerMethodField()
    referral_id = serializers.UUIDField(allow_null=True, read_only=True)

    class Meta(WalletEntrySerializer.Meta):
        fields = [*WalletEntrySerializer.Meta.fields, "created_by", "referral_id"]

    def get_created_by(self, entry) -> dict | None:
        return person(entry.created_by)


class ReferralRowSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    referrer = serializers.DictField()
    referee = serializers.DictField()
    status = serializers.CharField()
    reason_key = serializers.CharField(allow_null=True)
    comment = serializers.CharField()
    pending_at = serializers.DateTimeField()
    confirm_after = serializers.DateTimeField()
    decided_at = serializers.DateTimeField(allow_null=True)
    decided_by = serializers.DictField(allow_null=True)
    reward_multiplier = serializers.IntegerField(
        help_text="1 for a citizen and, since 2026-12-30, a Distributor; 0 for any other official (BVTGC-258); "
        "older Distributor referrals keep the multiplier they started with"
    )
    points = serializers.IntegerField(help_text="What the inviter earns or earned; 0 when the reward was not paid")
    allowed_actions = serializers.ListField(child=serializers.CharField())

    def _points(self, referral) -> int:
        from .services import referrer_points

        known = self.context.get("_points")
        if known is not None and referral.pk in known:
            return known[referral.pk]
        return referrer_points([referral])[referral.pk]

    def to_representation(self, referral) -> dict:
        pending = referral.status == referral.Status.PENDING
        return {
            "id": referral.id,
            "referrer": party(referral.referrer),
            "referee": party(referral.referee),
            "status": referral.status,
            "reason_key": referral.reason_key or None,
            "comment": referral.comment,
            "pending_at": referral.pending_at,
            "confirm_after": referral.confirm_after,
            "decided_at": referral.decided_at,
            "decided_by": person(referral.decided_by),
            "reward_multiplier": referral.reward_multiplier,
            "points": self._points(referral),
            "allowed_actions": ["confirm", "reject"] if pending else [],
        }


class CommentSerializer(serializers.Serializer):
    """A rejection's comment is shown in both citizens' histories."""

    comment = serializers.CharField(max_length=500)


class AdjustSerializer(serializers.Serializer):
    points = serializers.IntegerField(min_value=-MAX_ADJUSTMENT, max_value=MAX_ADJUSTMENT)
    reason = serializers.CharField(max_length=500, help_text="Shown in the citizen's wallet history")
    client_ref = serializers.UUIDField(
        required=False, help_text="One id per opened Adjust dialog: sent again after a lost answer, it counts once"
    )

    def validate_points(self, value):
        if value == 0:
            raise serializers.ValidationError(_("Give a number of points other than 0."))
        return value


class OfficialWalletRowSerializer(serializers.Serializer):
    """A row of the Super Admin's officials' wallets (official wallet, OFR-15). Callers prefetch the active
    role assignments as `active_roles` and select the wallet."""

    id = serializers.UUIDField()
    name = serializers.CharField()
    roles = serializers.ListField(child=serializers.CharField())
    mobile_last4 = serializers.CharField()
    email_hint = serializers.CharField()
    email_verified = serializers.BooleanField()
    contact_required = serializers.BooleanField()
    #: False: no phone recorded (confirmed in the console, or on an iPhone), so the same-phone rule cannot
    #: check this official's referrals; the Super Admin reviews them by hand.
    phone_recorded = serializers.BooleanField()
    referral_code = serializers.CharField(allow_null=True)
    confirmed_points = serializers.IntegerField()
    held_points = serializers.IntegerField()
    status = serializers.CharField()
    allowed_actions = serializers.ListField(child=serializers.CharField())

    def to_representation(self, user) -> dict:
        from django.core.exceptions import ObjectDoesNotExist

        from apps.audit.masking import mask_email

        try:
            wallet = user.wallet
        except ObjectDoesNotExist:
            wallet = None
        roles = sorted({ra.group.role_group.key for ra in getattr(user, "active_roles", [])})
        return {
            "id": user.pk,
            "name": user.name,
            "roles": roles,
            "mobile_last4": (user.mobile or "")[-4:],
            "email_hint": mask_email(user.email or ""),
            "email_verified": user.email_verified_at is not None,
            "contact_required": user.contact_required,
            "phone_recorded": bool(user.wallet_android_id_hash),
            "referral_code": user.referral_code,
            "confirmed_points": wallet.confirmed_points if wallet else 0,
            "held_points": wallet.held_points if wallet else 0,
            "status": user.status,
            "allowed_actions": ["adjust"] if wallet is not None and self.context.get("can_adjust") else [],
        }


class AdminEntryRowSerializer(AdminWalletEntrySerializer):
    """A row of the Super Admin's list of every entry (BVTGC-151): the entry and whose wallet it is."""

    citizen = serializers.SerializerMethodField()

    class Meta(AdminWalletEntrySerializer.Meta):
        fields = [*AdminWalletEntrySerializer.Meta.fields, "citizen"]

    def get_citizen(self, entry) -> dict:
        """Whose wallet: a citizen's or an official's (`is_official`); the key keeps its name for the console."""
        card = holder_card(entry.wallet.holder)
        return {key: card[key] for key in ("id", "name", "mobile_last4", "is_official")}
