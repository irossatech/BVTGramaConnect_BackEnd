"""Super Admin reports on the wallet, referrals and banners (2026-12-17; contract section 8, "Reports").

Same rules as the post reports in api.py: `days` from 1 to 366, CSV export with a BOM, `report.exported`. Each
report also needs its own permission (wallet.view_wallets or ads.manage_ad), and the wallet reports answer 404
while the wallet is off. No mobile number or email appears in any row: names, roles, areas and referral codes only.

Definitions:
- A referral counts in the window by the date it was decided (`decided_at`); points by the date they were
  confirmed (`WalletEntry.decided_at`, set for every confirmed entry).
- A banner "ran in the window" when its dates overlap the window (no start or no end counts as open), or when it
  was seen in it. Its views are the views made in the window, and its clicks the taps on its link in the window
  (once per install or official per day; 2026-12-29).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from typing import Callable

from django.db.models import Count, IntegerField, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.http import Http404
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.accounts import authz
from apps.accounts.models import RoleAssignment, User
from apps.ads.models import Ad, AdView
from apps.citizens.models import CitizenAccount
from apps.geography.areas import AreaDescriber, AreaRef
from apps.geography.models import AreaLevel, District, Mandal, Village
from apps.wallet.models import Referral, Wallet, WalletEntry
from grama.exceptions import ApiError, permission_denied

CONFIRMED = WalletEntry.Status.CONFIRMED
REFERRER_TYPES = ("citizen", "official")


def since(days: int):
    return timezone.now() - timedelta(days=days)


def decided_referrals(days: int):
    return Referral.objects.filter(decided_at__gte=since(days))


# --- GET /admin/reports/wallet/ --------------------------------------------------------------------------------

def report_wallet(days: int, request=None) -> dict:
    start = since(days)
    accounts = CitizenAccount.objects.aggregate(
        new=Count("pk", filter=Q(user__created_at__gte=start)),
        total=Count("pk", filter=Q(deleted_at__isnull=True)),
        deleted=Count("pk", filter=Q(deleted_at__gte=start)),
    )
    confirmed = Q(status=Referral.Status.CONFIRMED)
    referrals = decided_referrals(days).aggregate(
        confirmed=Count("pk", filter=confirmed),
        rejected=Count("pk", filter=Q(status=Referral.Status.REJECTED)),
        by_officials=Count("pk", filter=confirmed & Q(referrer_is_official=True)),
        by_citizens=Count("pk", filter=confirmed & Q(referrer_is_official=False)),
    )
    given = dict(
        WalletEntry.objects.filter(status=CONFIRMED, decided_at__gte=start)
        .order_by().values("kind").annotate(points=Sum("points")).values_list("kind", "points")
    )
    balance = Wallet.objects.aggregate(points=Coalesce(Sum("confirmed_points"), 0))["points"]
    return {
        "accounts": accounts,
        "referrals": referrals,
        "points_given": {kind: given.get(kind, 0) for kind in WalletEntry.Kind.values},
        "points_balance": balance,
    }


def csv_wallet(data) -> tuple[list[str], list[list]]:
    accounts, referrals, given = data["accounts"], data["referrals"], data["points_given"]
    header = [
        "New accounts", "Open accounts", "Deleted accounts", "Referrals confirmed", "Referrals rejected",
        "By officials", "By citizens", *[f"Points: {kind}" for kind in given], "Points balance",
    ]
    row = [
        accounts["new"], accounts["total"], accounts["deleted"], referrals["confirmed"], referrals["rejected"],
        referrals["by_officials"], referrals["by_citizens"], *given.values(), data["points_balance"],
    ]
    return header, [row]


# --- GET /admin/reports/referrals-by-area/ ---------------------------------------------------------------------

def report_referrals_by_area(days: int, request=None) -> list[dict]:
    """Per district, with its mandals: confirmed referrals in the window, new accounts in the window, and the
    points those referrals paid (the inviter's reward and the friend's welcome bonus). The area is the new
    citizen account's village. Grouped by village in the database, rolled up here (one row per village at most)."""
    start = since(days)
    empty = {"referrals": 0, "new_accounts": 0, "points": 0}
    by_village: dict[int, dict] = defaultdict(lambda: dict(empty))
    referrals = decided_referrals(days).filter(status=Referral.Status.CONFIRMED)
    for village_id, n in referrals.order_by().values("referee__village_id").annotate(n=Count("pk")).values_list(
        "referee__village_id", "n"
    ):
        by_village[village_id]["referrals"] = n
    for village_id, n in (
        CitizenAccount.objects.filter(user__created_at__gte=start)
        .order_by().values("village_id").annotate(n=Count("pk")).values_list("village_id", "n")
    ):
        by_village[village_id]["new_accounts"] = n
    for village_id, points in (
        WalletEntry.objects.filter(status=CONFIRMED, referral__in=referrals)
        .order_by().values("referral__referee__village_id").annotate(points=Sum("points"))
        .values_list("referral__referee__village_id", "points")
    ):
        by_village[village_id]["points"] = points or 0

    mandal_of = dict(Village.objects.filter(pk__in=list(by_village)).values_list("pk", "mandal_id"))
    by_mandal: dict[int, dict] = defaultdict(lambda: dict(empty))
    for village_id, counts in by_village.items():
        if village_id in mandal_of:
            for key, value in counts.items():
                by_mandal[mandal_of[village_id]][key] += value
    district_of = dict(Mandal.objects.filter(pk__in=list(by_mandal)).values_list("pk", "district_id"))
    by_district: dict[int, dict] = defaultdict(lambda: dict(empty))
    mandals_of: dict[int, list[int]] = defaultdict(list)
    for mandal_id, counts in by_mandal.items():
        district_id = district_of[mandal_id]
        mandals_of[district_id].append(mandal_id)
        for key, value in counts.items():
            by_district[district_id][key] += value

    districts = list(District.objects.order_by("name_en").values_list("pk", flat=True))
    describer = AreaDescriber()
    describer.prime([AreaRef(AreaLevel.DISTRICT, pk) for pk in districts] + [AreaRef(AreaLevel.MANDAL, pk) for pk in by_mandal])
    mandal_order = {pk: i for i, pk in enumerate(Mandal.objects.filter(pk__in=list(by_mandal)).order_by("name_en").values_list("pk", flat=True))}
    rows = []
    for district_id in districts:
        mandals = sorted(mandals_of[district_id], key=mandal_order.get)
        rows.append({
            "district": describer.describe(AreaRef(AreaLevel.DISTRICT, district_id)),
            **by_district.get(district_id, empty),
            "mandals": [
                {"mandal": describer.describe(AreaRef(AreaLevel.MANDAL, pk)), **by_mandal[pk]} for pk in mandals
            ],
        })
    return rows


def csv_referrals_by_area(data) -> tuple[list[str], list[list]]:
    rows = []
    for district in data:
        name = district["district"]["name"]
        rows.append([name, "", district["referrals"], district["new_accounts"], district["points"]])
        for mandal in district["mandals"]:
            rows.append([name, mandal["mandal"]["name"], mandal["referrals"], mandal["new_accounts"], mandal["points"]])
    return ["District", "Mandal", "Referrals", "New accounts", "Points"], rows


# --- GET /admin/reports/top-referrers/ -------------------------------------------------------------------------

def referrer_type(request) -> str:
    value = request.query_params.get("type", "citizen") if request is not None else "citizen"
    if value not in REFERRER_TYPES:
        raise ApiError("validation_error", _("type must be citizen or official."), fields={"type": [_("citizen or official.")]})
    return value


def top_referrers(days: int, request=None):
    """Inviters with confirmed referrals in the window, most first; counted and paged in the database."""
    official = referrer_type(request) == "official"
    referrals = decided_referrals(days).filter(status=Referral.Status.CONFIRMED, referrer_is_official=official)
    count = referrals.filter(referrer=OuterRef("pk")).order_by().values("referrer").annotate(n=Count("pk")).values("n")
    points = (
        WalletEntry.objects.filter(
            status=CONFIRMED, kind=WalletEntry.Kind.REFERRAL_REWARD, referral__in=referrals, wallet__holder=OuterRef("pk")
        )
        .order_by().values("wallet").annotate(p=Sum("points")).values("p")
    )
    return (
        User.objects.filter(pk__in=referrals.values("referrer_id"))
        .annotate(
            referrals=Coalesce(Subquery(count, output_field=IntegerField()), 0),
            points=Coalesce(Subquery(points, output_field=IntegerField()), 0),
        )
        .select_related("citizen_account")
        .order_by("-referrals", "-points", "name", "pk")
    )


def top_referrer_rows(users) -> list[dict]:
    users = list(users)
    first: dict = {}
    officials = [user for user in users if not hasattr(user, "citizen_account")]
    for assignment in (
        RoleAssignment.objects.filter(user__in=officials, is_active=True)
        .select_related("group__role_group")
        .order_by("group__role_group__rank", "assigned_at")
    ):
        first.setdefault(assignment.user_id, assignment)  # the highest role, the earliest assignment
    refs = {}
    for user in users:
        account = getattr(user, "citizen_account", None)
        if account is not None:
            refs[user.pk] = AreaRef(AreaLevel.VILLAGE, account.village_id)
        elif user.pk in first:
            refs[user.pk] = first[user.pk].area
    describer = AreaDescriber()
    describer.prime(refs.values())
    rows = []
    for user in users:
        account = getattr(user, "citizen_account", None)
        role = "CITIZEN" if account is not None else (first[user.pk].role if user.pk in first else "")
        rows.append({
            "name": user.name,
            "role": role,
            "area": describer.describe(refs[user.pk]) if user.pk in refs else None,
            "referrals": user.referrals,
            "points": user.points,
            "referral_code": account.referral_code if account is not None else (user.referral_code or ""),
        })
    return rows


def csv_top_referrers(data) -> tuple[list[str], list[list]]:
    return ["Name", "Role", "Area", "Referrals", "Points", "Referral code"], [
        [row["name"], row["role"], (row["area"] or {}).get("name", ""), row["referrals"], row["points"], row["referral_code"]]
        for row in data
    ]


# --- GET /admin/reports/banners/ -------------------------------------------------------------------------------

def banners(days: int, request=None):
    start = since(days)
    today, first_day = timezone.localdate(), timezone.localtime(start).date()
    in_window = Q(seen_by__created_at__gte=start)
    ran = (Q(starts_on__isnull=True) | Q(starts_on__lte=today)) & (Q(ends_on__isnull=True) | Q(ends_on__gte=first_day))
    seen = AdView.objects.filter(created_at__gte=start).values("ad_id")
    # Views and clicks are two joins on the same ad: distinct counts, so neither multiplies the other.
    return (
        Ad.objects.filter(ran | Q(pk__in=seen))
        .annotate(
            window_views=Count("seen_by", filter=in_window, distinct=True),
            citizen_views=Count("seen_by", filter=in_window & Q(seen_by__device__isnull=False), distinct=True),
            official_views=Count("seen_by", filter=in_window & Q(seen_by__user__isnull=False), distinct=True),
            window_clicks=Count("clicked_by", filter=Q(clicked_by__created_at__gte=start), distinct=True),
        )
        .order_by("-window_views", "-pk")
    )


def banner_rows(ads) -> list[dict]:
    ads = list(ads)
    describer = AreaDescriber()
    describer.prime([AreaRef(ad.area_level, ad.area_id) for ad in ads])
    return [
        {
            "id": ad.pk,
            "title": ad.title,
            "area": describer.describe(AreaRef(ad.area_level, ad.area_id)),
            "kind": "video" if ad.video else "image",
            "starts_on": ad.starts_on,
            "ends_on": ad.ends_on,
            "is_active": ad.is_active,
            "views": ad.window_views,
            "citizen_views": ad.citizen_views,
            "official_views": ad.official_views,
            "clicks": ad.window_clicks,
        }
        for ad in ads
    ]


def csv_banners(data) -> tuple[list[str], list[list]]:
    header = ["Title", "Area", "Kind", "Starts", "Ends", "Active", "Views", "Citizen views", "Official views", "Clicks"]
    return header, [
        [
            row["title"], (row["area"] or {}).get("name", ""), row["kind"],
            row["starts_on"].isoformat() if row["starts_on"] else "", row["ends_on"].isoformat() if row["ends_on"] else "",
            "yes" if row["is_active"] else "no", row["views"], row["citizen_views"], row["official_views"], row["clicks"],
        ]
        for row in data
    ]


# --- Registry --------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class GrowthReport:
    perm: str
    csv: Callable
    #: A whole report (dict or list), or for paged ones the queryset and the rows of a page.
    data: Callable | None = None
    queryset: Callable | None = None
    rows: Callable | None = None
    needs_wallet: bool = False

    def check(self, user) -> None:
        if not authz.can(user, self.perm, authz.PLATFORM):
            raise permission_denied()
        if self.needs_wallet:
            from apps.citizens.services_account import wallet_enabled

            if not wallet_enabled():
                raise Http404

    def everything(self, days: int, request):
        if self.data is not None:
            return self.data(days, request)
        return self.rows(self.queryset(days, request))


GROWTH_REPORTS = {
    "wallet": GrowthReport("wallet.view_wallets", csv_wallet, data=report_wallet, needs_wallet=True),
    "referrals-by-area": GrowthReport(
        "wallet.view_wallets", csv_referrals_by_area, data=report_referrals_by_area, needs_wallet=True
    ),
    "top-referrers": GrowthReport(
        "wallet.view_wallets", csv_top_referrers, queryset=top_referrers, rows=top_referrer_rows, needs_wallet=True
    ),
    "banners": GrowthReport("ads.manage_ad", csv_banners, queryset=banners, rows=banner_rows),
}
