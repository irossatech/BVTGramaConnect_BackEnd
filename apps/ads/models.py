"""Banner ads on the citizen's Home page. docs/api-contract.md, section 17.

The Super Admin makes an ad for one area, stored like a contact's area:
STATE means every village. A citizen sees the ads that are switched on,
inside their dates (both days included, India time) and meant for their
village or an area above it.
"""

from django.conf import settings
from django.db import models

from apps.geography.areas import AreaRef
from apps.geography.models import AreaLevel


def ad_image_path(instance, filename):
    return f"ads/{filename}"


def ad_video_path(instance, filename):
    return f"ads/{filename}"


class Ad(models.Model):
    title = models.CharField(max_length=80)
    #: Always a WebP the server made (longest side ADS_IMAGE_MAX_PX), never the uploaded file.
    #: A picture ad's picture, or a video ad's poster frame.
    image = models.FileField(upload_to=ad_image_path, max_length=200)
    #: MP4 or MOV as uploaded; empty for a picture ad.
    video = models.FileField(upload_to=ad_video_path, max_length=200, blank=True, default="")
    #: Whole seconds; null for a picture ad or when the length is unknown.
    duration_s = models.PositiveSmallIntegerField(null=True, blank=True)
    link = models.URLField(max_length=500, blank=True)
    area_level = models.CharField(max_length=10, choices=AreaLevel.choices)
    area_id = models.PositiveIntegerField()
    #: Null: from now on. Null ends_on: no end. Both days are included.
    starts_on = models.DateField(null=True, blank=True)
    ends_on = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    #: People who saw it (BVTGC-220): a cache of its AdView rows, raised with F() + 1 only when a new row is made,
    #: in the same transaction.
    views = models.PositiveIntegerField(default=0)
    #: Taps on its link (console review item 6, 2026-12-29): a cache of its AdClick rows, raised with F() + 1 only
    #: when a new row is made, in the same transaction.
    clicks = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["is_active", "area_level", "area_id"])]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(ends_on__isnull=True)
                | models.Q(starts_on__isnull=True)
                | models.Q(ends_on__gte=models.F("starts_on")),
                name="ad_ends_on_after_starts_on",
            ),
        ]
        # Platform-wide: only the Super Admin holds it (accounts/role_matrix.py).
        permissions = [("manage_ad", "Create, change and delete Home banner ads")]

    def __str__(self):
        return self.title

    @property
    def area(self) -> AreaRef:
        return AreaRef(self.area_level, self.area_id)


class AdView(models.Model):
    """One citizen app install, one citizen wallet account (2026-12-18), or one official (2026-12-16), that saw an ad
    (BVTGC-220): a picture once shown on Home, a video after AD_VIDEO_VIEW_SECONDS of watching. An install without a
    wallet login counts once per ad, a signed-in citizen once per ad whatever the phone, an official once per ad
    (the unique pairs; an empty column never clashes, on every database). Exactly one of `device`, `citizen_account`
    and `user` is set. Written only by apps.ads.services.count_view."""

    ad = models.ForeignKey(Ad, on_delete=models.CASCADE, related_name="seen_by")
    device = models.ForeignKey("citizens.CitizenDevice", on_delete=models.CASCADE, related_name="+", null=True, blank=True)
    user = models.ForeignKey("accounts.User", on_delete=models.CASCADE, related_name="+", null=True, blank=True)
    citizen_account = models.ForeignKey(
        "citizens.CitizenAccount", on_delete=models.CASCADE, related_name="+", null=True, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["ad", "device"], name="ad_view_once_per_device"),
            models.UniqueConstraint(fields=["ad", "user"], name="ad_view_once_per_user"),
            models.UniqueConstraint(fields=["ad", "citizen_account"], name="ad_view_once_per_citizen_account"),
            models.CheckConstraint(
                condition=(
                    models.Q(device__isnull=False, user__isnull=True, citizen_account__isnull=True)
                    | models.Q(device__isnull=True, user__isnull=False, citizen_account__isnull=True)
                    | models.Q(device__isnull=True, user__isnull=True, citizen_account__isnull=False)
                ),
                name="ad_view_device_user_or_account",
            ),
        ]

    def __str__(self):
        return f"ad {self.ad_id} seen"


class AdClick(models.Model):
    """One tap on an ad's link (console review item 6, 2026-12-29): sponsors pay for taps. A citizen app install
    counts once per ad per India day, an official once per ad per day. Exactly one of `device` and `user` is set.
    Written only by apps.ads.services.count_click."""

    ad = models.ForeignKey(Ad, on_delete=models.CASCADE, related_name="clicked_by")
    device = models.ForeignKey("citizens.CitizenDevice", on_delete=models.CASCADE, related_name="+", null=True, blank=True)
    user = models.ForeignKey("accounts.User", on_delete=models.CASCADE, related_name="+", null=True, blank=True)
    #: The India date of the tap: the "once a day" of the unique pairs.
    day = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["ad", "device", "day"], name="ad_click_once_per_device_day"),
            models.UniqueConstraint(fields=["ad", "user", "day"], name="ad_click_once_per_user_day"),
            models.CheckConstraint(
                condition=(
                    models.Q(device__isnull=False, user__isnull=True) | models.Q(device__isnull=True, user__isnull=False)
                ),
                name="ad_click_device_or_user",
            ),
        ]
        indexes = [models.Index(fields=["created_at"])]

    def __str__(self):
        return f"ad {self.ad_id} tapped"
