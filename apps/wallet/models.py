"""Citizens' wallets of points and their referrals (BVTGC-106, docs/api-contract.md, section 21).

Points are collect-only until Bills & Recharges go live; they never become cash and cannot be
transferred (requirements D4). The entries are the truth: Wallet's two numbers are a cache kept in
step in the same transaction, and a daily job checks them. Entries are never edited or deleted, only
reversed by a new entry. Written only by apps.wallet.services.
Design: docs/features/citizen-wallet/technical-implementation.md, section 4.2.
"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.utils import timezone


class Wallet(models.Model):
    """One per citizen account, and one per official once their email is confirmed (official wallet,
    lead's decision of 2026-12-10). PositiveIntegerField keeps both numbers at zero or above on every
    database, so a cache update below zero fails instead of saving.

    The holder is the user. A citizen account's primary key is its user's id, so wallets made before
    officials had them kept their ids when the owner moved from the account to the user; the column is
    still `account_id`.
    """

    holder = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, primary_key=True, related_name="wallet",
        db_column="account_id",
    )
    confirmed_points = models.PositiveIntegerField(default=0)
    held_points = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # Given to groups only in apps/accounts/role_matrix.py (BVTGC-121).
        permissions = [
            ("use_wallet", "Use one's own wallet and referral code (citizen accounts)"),
            ("view_wallets", "See citizens' wallets and referrals, and export them"),
            ("adjust_points", "Correct a citizen's points, with a reason"),
            ("review_referrals", "Confirm or reject referrals"),
        ]

    def __str__(self):
        return f"wallet {str(self.holder_id)[:8]}"


class Referral(models.Model):
    """A friend who signed up with a citizen's or an official's code (FR-17 to FR-25; official wallet OFR-7).
    PENDING while its points are held; the hourly job, or a Super Admin, confirms or rejects it with a
    conditional UPDATE on status. The referrer is a user (a citizen account's user, or an official); the
    referee is always a citizen account, since only citizens sign up."""

    class Status(models.TextChoices):
        PENDING = "PENDING"
        CONFIRMED = "CONFIRMED"
        REJECTED = "REJECTED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    referrer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="referrals_made", db_column="referrer_id"
    )
    #: Kept when the referral starts: 0 for an official who is not a Distributor (BVTGC-258: among officials only
    #: Distributors earn referral points). Until 2026-12-30 a Distributor's reward was this × the referral setting;
    #: since then it is 1 for every new referral that pays, and reward_points holds the points.
    referrer_is_official = models.BooleanField(default=False)
    reward_multiplier = models.PositiveSmallIntegerField(default=1)
    #: The inviter's reward, kept when the referral starts (owner's decision of 2026-12-30): REFERRAL_REWARD_POINTS
    #: for a citizen, DISTRIBUTOR_REFERRAL_POINTS for a Distributor, 0 for any other official. Null on older referrals,
    #: whose reward is the setting × reward_multiplier (services.referral_reward).
    reward_points = models.PositiveIntegerField(null=True, blank=True)
    #: A citizen is referred at most once (FR-22).
    referee = models.OneToOneField("citizens.CitizenAccount", on_delete=models.PROTECT, related_name="referral")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    #: Why it was rejected: referrer_blocked, referee_blocked (blocked on rows before 2026-12-12), deleted,
    #: not_active, monthly_limit or rejected (contract section 21).
    reason_key = models.CharField(max_length=30, blank=True)
    #: The Super Admin's comment when they confirmed or rejected it.
    comment = models.CharField(max_length=500, blank=True)
    pending_at = models.DateTimeField(default=timezone.now)
    confirm_after = models.DateTimeField()
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(fields=["status", "confirm_after"]),
            models.Index(fields=["referrer", "status", "decided_at"]),
        ]
        constraints = [
            models.CheckConstraint(condition=~Q(referrer=F("referee")), name="wallet_referral_not_self"),
        ]

    def __str__(self):
        return f"referral {str(self.id)[:8]}"


class WalletEntry(models.Model):
    """One change of points, append-only. `idempotency_key` is unique per wallet, so a retried job or
    request can never pay twice (for example `ref:<referral id>:referrer`)."""

    class Kind(models.TextChoices):
        REFERRAL_REWARD = "REFERRAL_REWARD"
        WELCOME_BONUS = "WELCOME_BONUS"
        ADJUSTMENT = "ADJUSTMENT"
        #: BVTGC-217: one per step reached, always CONFIRMED; reason_key "stay_<days>", key "stay:<account>:<days>".
        STAY_BONUS = "STAY_BONUS"
        #: BVTGC-254: points for a post that went live (positive), or taken back when it stopped being live
        #: (negative). Key "post:<post id>:<n>", n counting the post's entries; reason holds the post's title.
        POST_REWARD = "POST_REWARD"

    class Status(models.TextChoices):
        HELD = "HELD"
        CONFIRMED = "CONFIRMED"
        CANCELLED = "CANCELLED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    wallet = models.ForeignKey(Wallet, on_delete=models.PROTECT, related_name="entries")
    points = models.IntegerField()
    kind = models.CharField(max_length=20, choices=Kind.choices)
    status = models.CharField(max_length=10, choices=Status.choices)
    referral = models.ForeignKey(Referral, on_delete=models.PROTECT, null=True, blank=True, related_name="entries")
    #: Explains the entry in the history: same_phone, welcome_limit, no_device, not_active, ...
    reason_key = models.CharField(max_length=30, blank=True)
    #: An adjustment's or a rejection's text, as the Super Admin wrote it.
    reason = models.CharField(max_length=500, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    idempotency_key = models.CharField(max_length=64)
    created_at = models.DateTimeField(default=timezone.now)
    decided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["wallet", "-created_at"])]
        constraints = [
            models.CheckConstraint(condition=~Q(points=0), name="wallet_entry_points_not_zero"),
            # Only a Super Admin's adjustment, or a post's points taken back (BVTGC-254), may take points away.
            models.CheckConstraint(
                condition=Q(points__gt=0) | Q(kind__in=["ADJUSTMENT", "POST_REWARD"]),
                name="wallet_entry_negative_only_adjustment",
            ),
            models.UniqueConstraint(fields=["wallet", "idempotency_key"], name="wallet_entry_idempotency"),
        ]

    def __str__(self):
        return f"{self.kind.lower()} {self.points:+d}"
