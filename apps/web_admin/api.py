"""Dashboard and reports for Super Admins (docs/api-contract.md, section 8).

Used by the web console and the app's state console. Dates are bucketed in
Python in Asia/Kolkata time, so no database time-zone functions are needed
(MySQL without time-zone tables would otherwise return NULL).

Counts per district and mandal are grouped in the database: each post target is
mapped to its district (and mandal) in one query, so the number of queries does
not grow with the number of areas.
"""

from __future__ import annotations

import io
import json
from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.core.cache import caches
from django.db.models import Case, Count, F, IntegerField, Min, OuterRef, Q, Subquery, When
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.renderers import BaseRenderer
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from apps.accounts import authz
from apps.accounts.models import RoleAssignment, User
from apps.accounts.permissions import PLATFORM, HasPerm
from apps.audit.labels import action_label
from apps.audit.models import AuditLog
from apps.audit.services import record
from apps.geography.areas import AreaDescriber, AreaRef
from apps.geography.models import AreaLevel, District, Mandal, Village
from apps.notifications.models import Device
from grama.csvsafe import safe_writer
from grama.exceptions import ApiError, permission_denied
from grama.pagination import PageNumberPagination
from grama.params import is_number
from grama.renderers import JSONRenderer
from apps.posts.models import Post, PostStatus, PostTarget, ReviewAction
from apps.posts.services import runtime

from .growth_reports import GROWTH_REPORTS
from .permissions import client_via
from .transliteration import MAX_LENGTH, to_telugu

DECISIONS = [ReviewAction.Action.PUBLISH, ReviewAction.Action.RECHECK, ReviewAction.Action.DISCARD]
#: Phones seen within this many days count in the dashboard's app versions (BVTGC-90).
APP_VERSION_SEEN_DAYS = 30


def app_versions(now) -> list[dict]:
    """Phones by app version, from the version the app sends when it registers for push on start
    (officials' and citizens' phones alike), seen in the last APP_VERSION_SEEN_DAYS days. Newest
    build first; phones that never sent a version (builds before it) come last as "". Shows how many
    old installs are left before APP_MIN_VERSION is raised."""
    rows = (
        Device.objects.filter(last_seen__gte=now - timedelta(days=APP_VERSION_SEEN_DAYS))
        .values("app_version")
        .annotate(phones=Count("id"))
    )

    def build(version: str) -> int:
        # The version is whatever a phone sent, without login: is_number, not isdigit(), so "1.0+²" sorts
        # last instead of making the dashboard answer 500 for everyone (BE-ERR-201).
        number = (version or "").rpartition("+")[2]
        return int(number) if is_number(number) else -1

    return sorted(
        ({"version": row["app_version"], "phones": row["phones"]} for row in rows),
        key=lambda row: (-build(row["version"]), row["version"]),
    )


def area_admin_roles() -> list[str]:
    """Keys of the groups counted as area admins: they review posts and are not platform-wide."""
    return authz.role_keys_holding("posts.review_post", platform_wide=False)


def level_of_roles() -> dict[str, str]:
    """Role key -> the area level it is assigned at, from the role table."""
    return {key: role.level for key, role in authz.roles().items()}
#: Not live after a decision: discarded, taken down, or closed by a citizen block (2026-11-20).
REJECTED = [PostStatus.DISCARDED, PostStatus.UNPUBLISHED, PostStatus.BLOCKED]


def local_date(value):
    return timezone.localtime(value).date() if value else None


def hours_since(value, now) -> float | None:
    return round((now - value).total_seconds() / 3600, 1) if value else None


def escalation_hours() -> int:
    """The Super Admin's setting, read the one way every other part reads it (posts.services.runtime).

    This used to look for the key "review_escalation_hours", which nothing writes (the console saves
    "REVIEW_ESCALATION_HOURS"), so the dashboard and the review-time report ignored the setting. The
    old lower-case lookup found it only on MySQL, whose collation ignores case (audit BE-DB-021).
    """
    try:
        return int(runtime("REVIEW_ESCALATION_HOURS"))
    except (TypeError, ValueError):
        return settings.REVIEW_ESCALATION_HOURS


def days_param(request, default=30) -> int:
    raw = request.query_params.get("days", str(default))
    if not is_number(raw) or not 1 <= int(raw) <= 366:
        raise ApiError("validation_error", _("days must be between 1 and 366."), fields={"days": [_("1 to 366.")]})
    return int(raw)


def audit_entry(row: AuditLog, describer: AreaDescriber) -> dict:
    area = describer.describe(AreaRef(row.area_level, row.area_id)) if row.area_level and row.area_id else None
    return {
        "id": str(row.id),
        "at": row.created_at,
        "actor": {
            "id": str(row.actor_id) if row.actor_id else None,
            "name": row.actor_name or "System",
            "role": row.actor_role or "SYSTEM",
        },
        "action": row.action,
        "action_label": action_label(row.action),  # as in GET /audit/ (BVTGC-100)
        "type": row.type,
        "target_label": row.target_label,
        "target": {"type": row.target_type, "id": row.target_id} if row.target_type else None,
        "area": area,
        "via": row.via,
    }


def _count_fields(counted: str, status: str, *, distinct: bool = False) -> dict:
    """total / published / pending / rejected as database counts of `counted`, by the `status` field."""

    def count(condition=None):
        return Count(counted, distinct=distinct, filter=condition)

    return {
        "total": count(),
        "published": count(Q(**{status: PostStatus.PUBLISHED})),
        "pending": count(Q(**{status: PostStatus.PENDING})),
        "rejected": count(Q(**{f"{status}__in": REJECTED})),
    }


EMPTY_COUNTS = {"total": 0, "published": 0, "pending": 0, "rejected": 0}


def posts_counts(queryset) -> dict:
    """One aggregate query: four numbers, never a row per post."""
    return queryset.aggregate(**_count_fields("id", "status"))


def district_of_target():
    """A PostTarget's district: the district itself, a mandal's district, or a village's mandal's district.

    STATE targets have none, as in targets_within(): a post for Everyone counts in no district.
    """
    return Case(
        When(area_level=AreaLevel.DISTRICT, then=F("area_id")),
        When(
            area_level=AreaLevel.MANDAL,
            then=Subquery(Mandal.objects.filter(pk=OuterRef("area_id")).values("district_id")[:1]),
        ),
        When(
            area_level=AreaLevel.VILLAGE,
            then=Subquery(Village.objects.filter(pk=OuterRef("area_id")).values("mandal__district_id")[:1]),
        ),
        default=None,
        output_field=IntegerField(),
    )


def mandal_of_target():
    """A PostTarget's mandal: the mandal itself or a village's mandal; none for districts and the state."""
    return Case(
        When(area_level=AreaLevel.MANDAL, then=F("area_id")),
        When(
            area_level=AreaLevel.VILLAGE,
            then=Subquery(Village.objects.filter(pk=OuterRef("area_id")).values("mandal_id")[:1]),
        ),
        default=None,
        output_field=IntegerField(),
    )


def targets_by_area(posts, area):
    """The targets of `posts`, one group per area id given by `area` (district_of_target or mandal_of_target)."""
    return (
        PostTarget.objects.filter(post__in=posts)
        .annotate(area=area)
        .filter(area__isnull=False)
        .order_by()
        .values("area")
    )


def counts_by_area(posts, area) -> dict[int, dict]:
    """{area id: counts}. A post for several areas inside one area counts once there (distinct posts)."""
    rows = targets_by_area(posts, area).annotate(**_count_fields("post", "post__status", distinct=True))
    return {row["area"]: {key: row[key] for key in EMPTY_COUNTS} for row in rows}


class SuperAdminView(APIView):
    permission_classes = [IsAuthenticated, HasPerm("web_admin.view_reports", PLATFORM, gettext_lazy("Only Super Admins can do this."))]


#: The Dashboard's "Needs attention" risk counts (console review item 3, 2026-12-29): key -> audit action.
RISK_ACTIONS = {
    "wallet_mismatch": "wallet.mismatch",
    "push_failed": "push.failed",
    "email_failed": "email.failed",
    "locked_out": "auth.locked_out",
}
RISK_DAYS = 7


def risk_counts(now) -> dict[str, int]:
    """How many of each RISK_ACTIONS entry the audit log holds for the last RISK_DAYS days, in one grouped query."""
    rows = (
        AuditLog.objects.filter(created_at__gte=now - timedelta(days=RISK_DAYS), action__in=RISK_ACTIONS.values())
        .order_by().values("action").annotate(n=Count("id"))
    )
    found = {row["action"]: row["n"] for row in rows}
    return {key: found.get(action, 0) for key, action in RISK_ACTIONS.items()}


class DashboardView(SuperAdminView):
    permission_classes = [IsAuthenticated, HasPerm("web_admin.view_dashboard", PLATFORM, gettext_lazy("Only Super Admins can do this."))]

    @extend_schema(summary="Super Admin dashboard", responses=OpenApiTypes.OBJECT)  # contract, section 11
    def get(self, request):
        now = timezone.now()
        today = local_date(now)
        describer = AreaDescriber()
        posts = Post.objects.exclude(status=PostStatus.DRAFT)
        pending = posts.filter(status=PostStatus.PENDING)

        # One grouped query for every district: pending posts reaching it, and the oldest submission.
        pending_rows = {
            row["area"]: row
            for row in targets_by_area(pending, district_of_target()).annotate(
                n=Count("post", distinct=True), oldest=Min("post__submitted_at")
            )
        }
        districts = list(District.objects.active().order_by("name_en"))
        describer.prime([AreaRef(AreaLevel.DISTRICT, district.id) for district in districts])
        pending_by_district = []
        for district in districts:
            ref = AreaRef(AreaLevel.DISTRICT, district.id)
            row = pending_rows.get(district.id, {})
            pending_by_district.append(
                {
                    "district": describer.describe(ref),
                    "name_te": district.name_te,
                    "pending": row.get("n", 0),
                    "oldest_pending_hours": hours_since(row.get("oldest"), now),
                }
            )
        pending_by_district.sort(key=lambda row: (-row["pending"], row["district"]["name"]))

        start = today - timedelta(days=13)
        window_start = now - timedelta(days=15)
        submitted_days = defaultdict(int)
        published_days = defaultdict(int)
        for value in posts.filter(submitted_at__gte=window_start).values_list("submitted_at", flat=True):
            submitted_days[local_date(value)] += 1
        for value in posts.filter(published_at__gte=window_start).values_list("published_at", flat=True):
            published_days[local_date(value)] += 1
        posts_per_day = [
            {"date": day.isoformat(), "submitted": submitted_days[day], "published": published_days[day]}
            for day in (start + timedelta(days=offset) for offset in range(14))
        ]

        published_today = published_days[today]  # the same rows as above, not read again
        oldest_pending = pending.order_by("submitted_at").values_list("submitted_at", flat=True).first()
        admins = RoleAssignment.objects.filter(
            group__role_group__key__in=area_admin_roles(), is_active=True, user__is_active=True
        )
        recent_rows = list(AuditLog.objects.order_by("-created_at")[:6])
        describer.prime([AreaRef(row.area_level, row.area_id) for row in recent_rows if row.area_level and row.area_id])
        recent = [audit_entry(row, describer) for row in recent_rows]

        return Response(
            {
                "geo": {
                    "districts": District.objects.count(),
                    "mandals": Mandal.objects.count(),
                    "villages": Village.objects.count(),
                },
                "kpis": {
                    "total_posts": posts.count(),
                    "pending": pending.count(),
                    "pending_districts": sum(1 for row in pending_by_district if row["pending"]),
                    "oldest_pending_hours": hours_since(oldest_pending, now),
                    "escalated": pending.filter(escalated_at__isnull=False).count(),
                    "published_today": published_today,
                    "active_admins": admins.values("user_id").distinct().count(),
                    # Officials only: citizen wallet accounts are counted on their own page (BVTGC-121).
                    "active_users": User.objects.filter(is_active=True, citizen_account__isnull=True).count(),
                    "blocked_users": User.objects.filter(is_active=False, citizen_account__isnull=True).count(),
                    "live_villages": Village.objects.active().count(),
                    "inactive_villages": Village.objects.count() - Village.objects.active().count(),
                },
                "escalation_hours": escalation_hours(),
                "posts_per_day": posts_per_day,
                "pending_by_district": pending_by_district,
                "recent_activity": recent,
                "app_versions": app_versions(now),
                "risk": risk_counts(now),
            }
        )


# --- Reports ---------------------------------------------------------------------------


def window_posts(days: int):
    since = timezone.now() - timedelta(days=days)
    return Post.objects.exclude(status=PostStatus.DRAFT).filter(created_at__gte=since)


def report_summary(days: int) -> dict:
    return posts_counts(window_posts(days))


def report_posts_by_area(days: int) -> list[dict]:
    posts = window_posts(days)
    # A post for several areas counts once in each district and mandal it reaches: two grouped
    # queries in all, whatever the number of districts and mandals.
    by_district = counts_by_area(posts, district_of_target())
    by_mandal = counts_by_area(posts, mandal_of_target())
    districts = list(District.objects.order_by("name_en"))
    mandals_by_district: dict[int, list] = defaultdict(list)
    used = [mandal_id for mandal_id, counts in by_mandal.items() if counts["total"]]
    for mandal in Mandal.objects.filter(id__in=used).order_by("name_en"):
        mandals_by_district[mandal.district_id].append(mandal)
    describer = AreaDescriber()
    describer.prime(
        [AreaRef(AreaLevel.DISTRICT, district.id) for district in districts]
        + [AreaRef(AreaLevel.MANDAL, mandal_id) for mandal_id in used]
    )
    rows = []
    for district in districts:
        row = {
            "district": describer.describe(AreaRef(AreaLevel.DISTRICT, district.id)),
            **by_district.get(district.id, EMPTY_COUNTS),
        }
        row["mandals"] = [
            {"mandal": describer.describe(AreaRef(AreaLevel.MANDAL, mandal.id)), **by_mandal[mandal.id]}
            for mandal in mandals_by_district[district.id]
        ]
        rows.append(row)
    return rows


def decision_hours(decisions) -> list[tuple]:
    """(actor_id, actor_role, hours) for each decision, hours since the post's latest (re)submission.

    Decisions with no submission before them are left out. Shared by review-time and admin-activity,
    so both reports measure the same thing.

    The latest submission at or before each decision is found by the database (a correlated subquery),
    and the rows are streamed: no list of every decided post's id is sent back to it, however long the
    window (finding BE-DB-204).
    """
    latest_submission = (
        ReviewAction.objects.filter(
            post_id=OuterRef("post_id"),
            action__in=[ReviewAction.Action.SUBMIT, ReviewAction.Action.RESUBMIT],
            created_at__lte=OuterRef("created_at"),
        )
        .order_by("-created_at")
        .values("created_at")[:1]
    )
    rows = (
        decisions.annotate(submitted=Subquery(latest_submission))
        .filter(submitted__isnull=False)
        .order_by()
        .values_list("actor_id", "actor_role", "created_at", "submitted")
    )
    return [
        (actor_id, role, (at - submitted).total_seconds() / 3600)
        for actor_id, role, at, submitted in rows.iterator(chunk_size=2000)
    ]


def average(total: float, count: int) -> float | None:
    return round(total / count, 1) if count else None


def report_review_time(days: int) -> list[dict]:
    """Average hours from (re)submission to the first decision, per reviewer level."""
    since = timezone.now() - timedelta(days=days)
    decisions = ReviewAction.objects.filter(action__in=DECISIONS, created_at__gte=since).exclude(actor_role="")
    totals = defaultdict(lambda: [0.0, 0])
    levels = level_of_roles()
    for _actor_id, role, hours in decision_hours(decisions):
        level = levels.get(role)
        if level is None:
            continue
        totals[level][0] += hours
        totals[level][1] += 1
    hours = escalation_hours()
    return [
        {
            "level": level,
            "avg_hours": average(*totals[level]),
            "reviews": totals[level][1],
            "escalation_hours": hours,
        }
        for level in (AreaLevel.VILLAGE, AreaLevel.MANDAL, AreaLevel.DISTRICT, AreaLevel.STATE)
    ]


def _decisions(since, *actions):
    return ReviewAction.objects.filter(action__in=actions or DECISIONS, created_at__gte=since, actor__isnull=False)


def admin_activity_users(days: int):
    """Area admins with their decision counts in the window, most active first, then by name and id.

    The counting, ordering and paging happen in the database, so a page loads only its own admins
    (audit finding BE-DB-001, admin-activity).
    """
    since = timezone.now() - timedelta(days=days)

    def count(*actions):
        per_actor = (
            _decisions(since, *actions).filter(actor=OuterRef("pk")).order_by().values("actor").annotate(n=Count("pk"))
        )
        return Coalesce(Subquery(per_actor.values("n"), output_field=IntegerField()), 0)

    admins = RoleAssignment.objects.filter(group__role_group__key__in=area_admin_roles()).values("user_id")
    return (
        User.objects.filter(id__in=admins)
        .annotate(
            reviewed=count(),
            published=count(ReviewAction.Action.PUBLISH),
            recheck=count(ReviewAction.Action.RECHECK),
            discarded=count(ReviewAction.Action.DISCARD),
        )
        .order_by("-reviewed", "name", "id")
    )


def admin_activity_rows(users, days: int) -> list[dict]:
    """The report rows for these admins (one page, or all for the CSV): their highest role and its area,
    and the average review hours, in a fixed number of queries."""
    users = list(users)
    since = timezone.now() - timedelta(days=days)
    first: dict = {}
    for assignment in (
        RoleAssignment.objects.filter(user__in=users, group__role_group__key__in=area_admin_roles())
        .select_related("group__role_group")
        .order_by("group__role_group__rank", "assigned_at")
    ):
        first.setdefault(assignment.user_id, assignment)  # the highest role, the earliest assignment
    describer = AreaDescriber()
    describer.prime([assignment.area for assignment in first.values()])
    hours = defaultdict(list)
    for actor_id, _role, spent in decision_hours(_decisions(since).filter(actor__in=users)):
        hours[actor_id].append(spent)
    return [
        {
            "user": {"id": str(user.id), "name": user.name, "role": first[user.id].group.role_group.key},
            "area": describer.describe(first[user.id].area),
            "reviewed": user.reviewed,
            "published": user.published,
            "recheck": user.recheck,
            "discarded": user.discarded,
            "avg_review_hours": average(sum(hours[user.id]), len(hours[user.id])),
            "last_active_at": user.last_login,
        }
        for user in users
    ]


def report_admin_activity(days: int) -> list[dict]:
    """Every admin's row (the CSV export); the screen pages with admin_activity_users() instead."""
    return admin_activity_rows(admin_activity_users(days), days)


REPORTS = {
    "summary": report_summary,
    "posts-by-area": report_posts_by_area,
    "review-time": report_review_time,
    "admin-activity": report_admin_activity,
}


class ReportView(SuperAdminView):
    report = ""

    @extend_schema(summary="Super Admin report", responses=OpenApiTypes.OBJECT)  # contract, section 11
    def get(self, request):
        growth = GROWTH_REPORTS.get(self.report)
        if growth is not None:
            growth.check(request.user)
        days = days_param(request)
        if growth is not None and growth.queryset is not None:
            paginator = PageNumberPagination()
            page = paginator.paginate_queryset(growth.queryset(days, request), request, view=self)
            response = paginator.get_paginated_response(growth.rows(page))
            response.data["days"] = days
            return response
        if growth is not None:
            data = growth.data(days, request)
            return Response(data if isinstance(data, list) else {"days": days, **data})
        if self.report == "admin-activity":
            paginator = PageNumberPagination()
            page = paginator.paginate_queryset(admin_activity_users(days), request, view=self)
            response = paginator.get_paginated_response(admin_activity_rows(page, days))
            response.data["days"] = days
            return response
        data = REPORTS[self.report](days)
        return Response(data if isinstance(data, list) else {**data, "days": days})


def csv_rows(report: str, data) -> tuple[list[str], list[list]]:
    if report == "summary":
        return ["Total", "Published", "Pending", "Rejected"], [[data["total"], data["published"], data["pending"], data["rejected"]]]
    if report == "posts-by-area":
        rows = []
        for district in data:
            rows.append([district["district"]["name"], "", district["total"], district["published"], district["pending"], district["rejected"]])
            for mandal in district["mandals"]:
                rows.append([district["district"]["name"], mandal["mandal"]["name"], mandal["total"], mandal["published"], mandal["pending"], mandal["rejected"]])
        return ["District", "Mandal", "Total", "Published", "Pending", "Rejected"], rows
    if report == "review-time":
        return ["Level", "Average hours", "Reviews", "Escalation hours"], [
            [row["level"], row["avg_hours"] if row["avg_hours"] is not None else "", row["reviews"], row["escalation_hours"]] for row in data
        ]
    return ["Name", "Role", "Area", "Reviewed", "Published", "Recheck", "Discarded", "Average review hours", "Last active"], [
        [
            row["user"]["name"], row["user"]["role"], (row["area"] or {}).get("name", ""),
            row["reviewed"], row["published"], row["recheck"], row["discarded"],
            row["avg_review_hours"] if row["avg_review_hours"] is not None else "",
            timezone.localtime(row["last_active_at"]).strftime("%Y-%m-%d %H:%M") if row["last_active_at"] else "",
        ]
        for row in data
    ]


class CSVRenderer(BaseRenderer):
    """Lets DRF accept ?format=csv. The view builds the CSV itself; errors still go out as JSON."""

    media_type = "text/csv"
    format = "csv"
    charset = "utf-8"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if isinstance(data, (bytes, str)):
            return data
        return json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")


class ReportExportView(SuperAdminView):
    renderer_classes = [JSONRenderer, CSVRenderer]

    def handle_exception(self, exc):
        # Errors always go out as JSON, even when ?format=csv picked the CSV renderer.
        response = super().handle_exception(exc)
        # finalize_response copies the request's renderer onto the response.
        self.request.accepted_renderer = response.accepted_renderer = JSONRenderer()
        self.request.accepted_media_type = response.accepted_media_type = JSONRenderer.media_type
        return response

    @extend_schema(summary="Download a report as CSV", responses={(200, "text/csv"): bytes})
    def get(self, request, report):
        growth = GROWTH_REPORTS.get(report)
        if report not in REPORTS and growth is None:
            raise ApiError("not_found", _("No such report."), status=404)
        if growth is not None:
            growth.check(request.user)
        if request.query_params.get("format", "csv") != "csv":
            raise ApiError("validation_error", _("Only CSV export is available."), fields={"format": [_("Use csv.")]})
        days = days_param(request)
        if growth is not None:
            header, rows = growth.csv(growth.everything(days, request))
        else:
            header, rows = csv_rows(report, REPORTS[report](days))
        buffer = io.StringIO()
        buffer.write("﻿")  # BOM: Excel then reads Telugu correctly
        writer = safe_writer(buffer)  # names and titles never run as spreadsheet formulas
        writer.writerow(header)
        writer.writerows(rows)
        record(
            "report.exported",
            actor=request.user,
            target_label=f"{report} ({days} days)",
            via=client_via(request),
            data={"report": report, "days": days, "format": "csv"},
        )
        response = HttpResponse(buffer.getvalue().encode("utf-8"), content_type="text/csv; charset=utf-8")
        stamp = timezone.localtime().strftime("%Y%m%d")
        response["Content-Disposition"] = f'attachment; filename="grama-{report}-{stamp}.csv"'
        return response

# --- Telugu name suggestions -----------------------------------------------------------------


class HasAnyRole(BasePermission):
    """Any official role anywhere (every role uses the name forms); an account without one, or a citizen's
    wallet account, gets 403 (BVTGC-121)."""

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False  # 401
        if not authz.official_grants(request.user):
            raise permission_denied()
        return True


class TransliterateThrottle(UserRateThrottle):
    # The shared "throttle" cache (a database table in production), not the per-process default:
    # with several workers each would otherwise count on its own.
    cache = caches["throttle"]

    scope = "transliterate"


class TransliterateQuery(serializers.Serializer):
    text = serializers.CharField(max_length=MAX_LENGTH, trim_whitespace=True)


class TransliterateView(APIView):
    """English name -> Telugu spelling, for the Telugu name boxes (docs/api-contract.md, section 19).

    Only a suggestion: "" when nothing is found, the provider fails or the feature is off, never 5xx.
    """

    permission_classes = [HasAnyRole]
    throttle_classes = [TransliterateThrottle]

    @extend_schema(
        summary="Telugu spelling of an English name (a suggestion for the Telugu name box)",
        parameters=[OpenApiParameter("text", OpenApiTypes.STR, required=True, description="1-150 characters")],
        responses=inline_serializer("Transliteration", {"te": serializers.CharField()}),
    )
    def get(self, request):
        query = TransliterateQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        return Response({"te": to_telugu(query.validated_data["text"])})
