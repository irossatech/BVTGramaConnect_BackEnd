"""DRF permission classes on top of accounts.authz.

    permission_classes = [HasPerm("audit.view_audit_log", PLATFORM)]
    permission_classes = [HasPerm("posts.view_review_queue")]          # held in any area

has_permission() asks authz.can(user, perm, target). has_object_permission()
asks it again for the object's own area (obj.target for posts, obj.area for
anything else with an area), so DRF's get_object() refuses objects outside
the user's areas with 404 not_found: an object out of reach stays hidden
(.claude/conventions.md). Creating something outside the area is a different
case, answered 403 out_of_area by the code that creates it.
"""

from __future__ import annotations

from django.http import Http404
from django.utils.translation import gettext_lazy as _
from rest_framework.permissions import BasePermission

from grama.exceptions import permission_denied

from . import authz
from .authz import ANYWHERE, PLATFORM  # noqa: F401  (re-exported for views)


def object_area(obj):
    for name in ("target", "area"):
        value = getattr(obj, name, None)
        if isinstance(value, authz.AreaRef):
            return value
    return None


class HasPerm(BasePermission):
    """Allow the request when the user holds `perm` over `target` (ANYWHERE by default)."""

    def __init__(self, perm: str, target=ANYWHERE, message=None):
        self.perm = perm
        self.target = target
        self.message = message or _("Your role does not allow this.")

    def __call__(self):
        # DRF instantiates each entry of permission_classes; an instance stands for itself.
        return self

    def __repr__(self) -> str:
        return f"HasPerm({self.perm!r}, {self.target!r})"

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False  # 401 not_authenticated
        if not authz.can(user, self.perm, self.target):
            raise permission_denied(self.message)
        return True

    def has_object_permission(self, request, view, obj):
        area = object_area(obj)
        if area is not None and not authz.can(request.user, self.perm, area):
            raise Http404  # 404 not_found, the same answer as an id that does not exist
        return True


class IsOfficialAccount(BasePermission):
    """Logged in, and not a citizen's wallet account (BVTGC-121).

    For the officials' endpoints that need no particular permission: GET /me/, the password change,
    the notification inbox and /posts/. A citizen account gets 403 permission_denied there; it has
    its own endpoints (docs/api-contract.md, section 21).
    """

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False  # 401 not_authenticated
        if authz.is_citizen_account(user):
            raise permission_denied()
        return True


#: Holding any of these makes a role work with posts (/posts/). Every official group but the Distributor does.
POST_WORK = frozenset({"posts.create_post", "posts.review_post", "posts.takedown_post"})


class WorksWithPosts(IsOfficialAccount):
    """An official whose role posts, reviews or takes down posts. The Distributor (owner's decision of 2026-12-16:
    Home and Bills & Recharges only) gets 403 permission_denied on /posts/, like a citizen account."""

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        if not POST_WORK & set(authz.permissions(request.user)):
            raise permission_denied()
        return True


class IsCitizenAccount(BasePermission):
    """Logged in with a citizen's wallet account. For /citizen/account/ and the other citizen-only endpoints:
    officials hold wallet.use_wallet too since they have wallets (official wallet), but not a citizen account."""

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False  # 401 not_authenticated
        if not authz.is_citizen_account(user):
            raise permission_denied()
        return True


class ManagesUsers(BasePermission):
    """The user may give at least one role somewhere (any manage_* permission over a lower group)."""

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if not authz.assignable_roles(user):
            raise permission_denied(_("Your role cannot manage users."))
        return True

class CanReadApiDocs(BasePermission):
    """/api/schema/ and /api/docs/ (SPECTACULAR_SETTINGS["SERVE_PERMISSIONS"]).

    Open while API_DOCS_PUBLIC is on (development by default, and the qa server's .env, where the client teams
    read Swagger). Otherwise, as in production, only console users: the schema maps every
    endpoint, the admin ones included.
    """

    def has_permission(self, request, view):
        from django.conf import settings

        if settings.API_DOCS_PUBLIC:
            return True
        user = request.user
        if not user or not user.is_authenticated:
            return False  # 401 not_authenticated
        if not authz.can(user, "web_admin.access_web_console"):
            raise permission_denied(_("Only Super Admins can read the API documentation here."))
        return True
