"""Bills and recharges on the citizen's Home (docs/api-contract.md, section 18).

A list of its own, next to the services (apps.service_requests): the Super Admin adds,
changes, hides and reorders them. Tapping one shows "coming soon" in the app: there is
no payment and no request behind a bill yet.
"""

from django.core.validators import MaxValueValidator
from django.db import models

#: Icons the app and the console draw (the server only checks the key).
ICONS = ["power", "water", "gas", "mobile", "landline", "dth", "broadband", "fastag", "credit_card", "bill"]
COLORS = ["orange", "blue", "green", "purple", "teal"]
DEFAULT_ICON = "bill"


def bill_logo_path(instance, filename):
    return f"bills/{filename}"


class Bill(models.Model):
    """One bill or recharge on the citizen's Home, hidden with is_active; edited and deleted only while hidden (2026-11-26).

    The app shows `logo` (an image the Super Admin uploaded) when there is one, else draws `icon`.
    """

    #: Made by the server from name_en on create; never changes. Unique among bills only.
    key = models.SlugField(max_length=40, unique=True)
    name_en = models.CharField(max_length=60)
    name_te = models.CharField(max_length=60, blank=True)
    icon = models.CharField(max_length=30, choices=[(icon, icon) for icon in ICONS], default=DEFAULT_ICON)
    #: Optional uploaded logo, re-encoded as WebP by grama.logos. Empty: the app draws `icon`.
    logo = models.FileField(upload_to=bill_logo_path, max_length=200, blank=True)
    color = models.CharField(max_length=10, choices=[(color, color) for color in COLORS])
    is_active = models.BooleanField(default=True)
    #: Percent off for subscribed citizens (BVTGC-250), 0 to 100. Only saved and sent for now: used when recharges
    #: start.
    discount_percent = models.PositiveSmallIntegerField(default=0, validators=[MaxValueValidator(100)])
    #: Bills have their own order, independent of the services'.
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["order", "id"]
        permissions = [
            ("manage_bills", "Add, change, hide and reorder the bills and recharges on Home"),
            # The Distributor's (owner's decision of 2026-12-16); recharges themselves are not built yet.
            ("make_recharge", "Make a bill payment or recharge (Distributor)"),
            # BVTGC-260: who may send a recharge in their own area (the Distributor and District, Mandal and Village
            # Admins). Not make_recharge, which makes its holder the village's Distributor.
            ("send_recharge", "Send a bill payment or recharge in one's own area"),
        ]

    def __str__(self):
        return self.name_en
