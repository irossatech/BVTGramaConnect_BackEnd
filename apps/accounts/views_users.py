"""User management. docs/api-contract.md, section 3, and the matrix in docs/authorization.md.

Every rule comes from permissions (accounts.authz), checked per area:
- Giving, moving or removing a role needs that role's manage permission
  (accounts.manage_village_admin, ...) over the area, through an assignment
  ranked strictly higher than the role.
- Blocking, resetting a password, unlocking and moving a role also need
  accounts.block_user, reset_password, unlock_user or reassign_user, under the
  same rule, for every assignment the person holds.

Users outside the actor's reach are invisible: reading or changing them
answers 404. Creating a user or an assignment in an area outside it answers
403 out_of_area; a role the actor may not give at all answers 403 permission_denied.

The Super Admin role is a peer role (peers.py): a Super Admin gives it with their own
password, never to the point of more than MAX_SUPER_ADMINS, and never takes the last one away.
"""

import functools

from django.db import IntegrityError, transaction
from datetime import timedelta

from django.db.models import Count, F, Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.translation import gettext as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.audit.masking import changes
from apps.audit.services import record
from apps.citizens import distributors
from apps.geography.areas import AreaRef, area_exists, within_q
from apps.geography.models import AreaLevel
from grama.exceptions import ApiError, out_of_area, permission_denied
from grama.params import is_number

from . import authz, contact, lockout, peers
from .authentication import client_via
from .authz import ANYWHERE, RoleInfo
from .credentials import check_new_password, confirm_own_password, set_temporary_password
from .models import RoleAssignment, User, canonical_email, normalize_login, normalize_username
from .permissions import ManagesUsers
from .signals import super_admin_added
from .serializers import (
    HIDE_CONTACT,
    BlockSerializer,
    PasswordResetSerializer,
    RoleAssignmentCreateSerializer,
    RoleAssignmentSerializer,
    RoleAssignmentUpdateSerializer,
    UserCountsSerializer,
    UserCreateSerializer,
    UserSerializer,
    UserUpdateSerializer,
    prime_describer,
)
from .tokens import block_user, revoke_all_sessions, unblock_user


def via(request) -> str:
    return client_via(request)


def check_assignment_allowed(actor, role: RoleInfo, area: AreaRef) -> None:
    """Raise unless `actor` may give `role` in `area` to someone."""
    if role.level != area.level:
        level = str(AreaLevel(role.level).label).lower()  # "village", or the Telugu word
        raise ApiError(
            "validation_error",
            _("This role is assigned to a %(level)s.") % {"level": level},
            fields={"area": [_("Must be a %(level)s.") % {"level": level}]},
        )
    if not area_exists(area, active_only=True):
        raise ApiError(
            "validation_error",
            _("No such active area."),
            fields={"area": [_("No such active area.")]},
        )
    if not authz.can_assign(actor, role, ANYWHERE):
        raise permission_denied(_("Your role cannot give this role."))
    if not authz.can_assign(actor, role, area):
        raise out_of_area()


def check_giving_peer_role(request, role: RoleInfo, current_password: str, user: User | None = None) -> None:
    """Giving the Super Admin role: the actor's own password (S1) and room under the limit (S4)."""
    if not peers.is_peer_role(role):
        return
    confirm_own_password(request.user, current_password, via=via(request), purpose="give_super_admin")
    peers.check_room_for_one_more(role, user)


def announce_peer(request, role: RoleInfo, user: User) -> None:
    """After commit, let the other Super Admins know (notifications listens; S7)."""
    if peers.is_peer_role(role):
        actor = request.user
        transaction.on_commit(lambda: super_admin_added.send(sender=User, actor=actor, user=user))


def require_action(actor, perm: str, target: User, message) -> None:
    if not authz.can_act_on(actor, perm, target):
        raise permission_denied(message)


def duplicate(message, field: str) -> ApiError:
    return ApiError("duplicate", message, status=status.HTTP_409_CONFLICT, fields={field: [message]})


def duplicates_as_conflict(view):
    """A username or mobile number taken by another request at the same moment: the database's unique rule
    refuses the second save; answer 409 duplicate as the checks before the save do, never a 500 (BE-DB-014)."""

    @functools.wraps(view)
    def wrapper(self, request, *args, **kwargs):
        try:
            return view(self, request, *args, **kwargs)
        except IntegrityError:
            data = request.data if hasattr(request.data, "get") else {}
            username = normalize_username(data.get("username"))
            if username and User.objects.filter(username=username).exists():
                raise duplicate(_("This username is taken."), "username") from None
            mobile = (data.get("mobile") or "").strip()
            if mobile and User.objects.filter(mobile=mobile).exists():
                raise duplicate(_("This mobile number already belongs to an official."), "mobile") from None
            email = normalize_login(data.get("email"))
            if email and User.objects.filter(email_key=canonical_email(email)).exists():
                raise duplicate(_("This email already belongs to an official."), "email") from None
            raise

    return wrapper


def assignments_prefetch() -> Prefetch:
    return Prefetch("role_assignments", queryset=RoleAssignment.objects.select_related("group__role_group"))


#: ?ordering= of the users list (console review item 5, 2026-12-29).
ORDERINGS = {
    # Newest first is the default (2026-12-30: a user just added is the first row); by name on request.
    "-created_at": ("-created_at", "-id"),
    "name": ("name", "id"),
    "last_login_at": (F("last_login").asc(nulls_first=True), "name", "id"),
    "-last_login_at": (F("last_login").desc(nulls_last=True), "name", "id"),
}

#: The largest ?inactive_days= (about ten years), so the date stays in range on every database.
MAX_INACTIVE_DAYS = 3650

LIST_PARAMETERS = [
    OpenApiParameter("role", OpenApiTypes.STR, description="Role key, for example VILLAGE_ADMIN."),
    OpenApiParameter("status", OpenApiTypes.STR, enum=["ACTIVE", "BLOCKED"]),
    OpenApiParameter("level", OpenApiTypes.STR, enum=[lv.value for lv in AreaLevel], description="With area_id: users inside that area."),
    OpenApiParameter("area_id", OpenApiTypes.INT),
    OpenApiParameter("district", OpenApiTypes.INT, description="Short for level=DISTRICT&area_id=…"),
    OpenApiParameter("q", OpenApiTypes.STR, description="Name, Telugu name, username, email or mobile."),
    OpenApiParameter(
        "contact_details", OpenApiTypes.STR, enum=["not_confirmed", "confirmed"],
        description="not_confirmed: officials who still have to add or confirm their email and mobile",
    ),
    OpenApiParameter(
        "contact", OpenApiTypes.STR, enum=["0"],
        description="0: rows without the full mobile and email (mobile_last4 and email_masked only)",
    ),
    OpenApiParameter("signed_in", OpenApiTypes.STR, enum=["never"], description="never: officials who never signed in"),
    OpenApiParameter("inactive_days", OpenApiTypes.INT,
                     description="No sign-in in the last n days, people who never signed in included"),
    OpenApiParameter("locked", OpenApiTypes.STR, enum=["1"], description="1: officials locked out right now"),
    OpenApiParameter(
        "ordering", OpenApiTypes.STR, enum=list(ORDERINGS),
        description="Newest added first by default (-created_at); name; or by last sign-in. Never signed in: last for "
        "-last_login_at, first for last_login_at",
    ),
]

CREATED_RESPONSE = inline_serializer(
    "UserCreated",
    fields={"user": UserSerializer(), "temporary_password": serializers.CharField(required=False)},
)


class UserViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [IsAuthenticated, ManagesUsers]
    serializer_class = UserSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        return (
            authz.manageable_users(self.request.user)
            .select_related("created_by")
            .prefetch_related(assignments_prefetch())
            .order_by("-created_at", "-id")
        )

    def _data(self, users, *, many=False, hide_contact=False):
        rows = list(users) if many else [users]
        context = self.get_serializer_context()
        if not many:
            context["citizen_counts"] = distributors.counts_for(users)
        context[HIDE_CONTACT] = hide_contact
        prime_describer(context, rows)
        authz.prime(self.request.user, [ra.area for user in rows for ra in user.role_assignments.all()])
        context["locked_usernames"] = lockout.locked_usernames([user.username for user in rows])
        return UserSerializer(rows if many else users, many=many, context=context).data

    def _respond(self, user, *, status_code=status.HTTP_200_OK, temporary_password=None, wrap=False):
        data = self._data(self.get_queryset().get(pk=user.pk))
        if not wrap:
            return Response(data, status=status_code)
        body = {"user": data}
        if temporary_password:
            body["temporary_password"] = temporary_password
        return Response(body, status=status_code)

    # --- Reading ----------------------------------------------------------------

    def _area_and_text_filters(self, queryset):
        params = self.request.query_params
        level, area_id = params.get("level"), params.get("area_id")
        if params.get("district"):
            level, area_id = AreaLevel.DISTRICT, params["district"]
        if level or area_id:
            if level not in AreaLevel.values or not is_number(area_id):
                raise ApiError(
                    "validation_error",
                    _("Give both level and area_id."),
                    fields={"area_id": [_("Give a level and a numeric area_id.")]},
                )
            inside = RoleAssignment.objects.filter(within_q(AreaRef(level, int(area_id))))
            queryset = queryset.filter(id__in=inside.values("user_id"))
        query = params.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(name__icontains=query)
                | Q(name_te__icontains=query)
                | Q(username__icontains=query)
                | Q(email__icontains=query)
                | Q(mobile__contains=query)
            )
        return queryset

    def _activity_filters(self, queryset):
        """?signed_in=never, ?inactive_days=n and ?locked=1 (console review item 5, 2026-12-29)."""
        params = self.request.query_params
        signed_in = params.get("signed_in", "").strip().lower()
        if signed_in:
            if signed_in != "never":
                message = _("Use signed_in=never.")
                raise ApiError("validation_error", message, fields={"signed_in": [message]})
            queryset = queryset.filter(last_login__isnull=True)
        days = params.get("inactive_days", "").strip()
        if days:
            if not is_number(days) or not 1 <= int(days) <= MAX_INACTIVE_DAYS:
                message = _("Give a number of days from 1 to %(n)d.") % {"n": MAX_INACTIVE_DAYS}
                raise ApiError("validation_error", message, fields={"inactive_days": [message]})
            since = timezone.now() - timedelta(days=int(days))
            queryset = queryset.filter(Q(last_login__isnull=True) | Q(last_login__lt=since))
        if params.get("locked") in ("1", "true", "True"):
            # Axes keeps only a keyed hash of each username, so the few locked keys are matched in Python against
            # the usernames left after the other filters.
            keys = lockout.locked_login_keys()
            if not keys:
                return queryset.none()
            ids = [
                pk for pk, username in queryset.order_by().values_list("id", "username")
                if lockout.login_key(username) in keys
            ]
            queryset = queryset.filter(id__in=ids)
        return queryset

    def _ordering(self, queryset):
        wanted = self.request.query_params.get("ordering", "").strip()
        if not wanted:
            return queryset
        if wanted not in ORDERINGS:
            message = _("Unknown ordering.")
            raise ApiError("validation_error", message, fields={"ordering": list(ORDERINGS)})
        return queryset.order_by(*ORDERINGS[wanted])

    def _role_filter(self, queryset):
        role = (self.request.query_params.get("role") or "").strip().upper()
        if role:
            if role not in authz.roles():
                raise ApiError("validation_error", _("Unknown role."), fields={"role": [_("Unknown role.")]})
            queryset = queryset.filter(id__in=RoleAssignment.objects.of_role(role).values("user_id"))
        return queryset

    def _status_filters(self, queryset):
        params = self.request.query_params
        user_status = (params.get("status") or "").upper()
        if user_status:
            if user_status not in ("ACTIVE", "BLOCKED"):
                raise ApiError("validation_error", _("Unknown status."), fields={"status": [_("Unknown status.")]})
            queryset = queryset.filter(is_active=user_status == "ACTIVE")
        return contact.contact_details_filter(queryset, params)

    @staticmethod
    def _counts(queryset, without_role) -> dict:
        """The pills' counts over `queryset` (every filter but status and contact_details, which are the pills
        themselves); by_role over `without_role`, so every role's number stays visible while one is picked."""
        by_role = (
            RoleAssignment.objects.filter(user__in=without_role.values("id"))
            .values("group__role_group__key")
            .annotate(users=Count("user", distinct=True))
        )
        return {
            "total": queryset.count(),
            "active": queryset.filter(is_active=True).count(),
            "blocked": queryset.filter(is_active=False).count(),
            "by_role": {row["group__role_group__key"]: row["users"] for row in by_role if row["group__role_group__key"]},
            "contact_not_confirmed": queryset.filter(contact.not_confirmed_q()).count(),
        }

    @extend_schema(
        summary="Users you may manage",
        parameters=LIST_PARAMETERS,
        responses=inline_serializer(
            "UserPage",
            fields={
                "count": serializers.IntegerField(),
                "next": serializers.URLField(allow_null=True),
                "previous": serializers.URLField(allow_null=True),
                "results": UserSerializer(many=True),
                "counts": UserCountsSerializer(),
            },
        ),
    )
    def list(self, request, *args, **kwargs):
        base = self._activity_filters(self._area_and_text_filters(self.get_queryset()))
        with_role = self._role_filter(base)
        # Counts follow the role filter too, not status or contact_details (the pills themselves).
        counts = self._counts(with_role.order_by(), base.order_by())
        page = self.paginate_queryset(self._ordering(self._status_filters(with_role)))
        # contact=0 (BVTGC-75): rows without the full mobile and email; GET /users/{id}/ has them.
        hide_contact = request.query_params.get("contact") == "0"
        response = self.get_paginated_response(self._data(page, many=True, hide_contact=hide_contact))
        response.data["counts"] = counts
        return response

    @extend_schema(summary="One user you may manage")
    def retrieve(self, request, *args, **kwargs):
        return Response(self._data(self.get_object()))

    # --- Writing ----------------------------------------------------------------

    @extend_schema(
        summary="Add an official with a temporary password (generated and shown once when left out)",
        request=UserCreateSerializer,
        responses={201: CREATED_RESPONSE},
    )
    @duplicates_as_conflict
    def create(self, request, *args, **kwargs):
        data = UserCreateSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        values = data.validated_data
        role, area = values["role"], values["area"]
        check_assignment_allowed(request.user, role, area)
        check_giving_peer_role(request, role, values["current_password"])
        if User.objects.filter(username=values["username"]).exists():
            raise duplicate(_("This username is taken."), "username")
        # One email and one number per person, officials and citizen accounts alike (official wallet, OFR-2, OQ1).
        contact.check_free(email=values["email"], mobile=values["mobile"])
        user = User(
            username=values["username"],
            email=values["email"],
            mobile=values["mobile"],
            name=values["name"],
            name_te=values["name_te"],
            preferred_language=values["preferred_language"],
            created_by=request.user,
        )
        if values["password"]:
            check_new_password(values["password"], user, group_ids=[role.group_id])

        try:
            with transaction.atomic():
                peers.lock(role)
                user.set_unusable_password()
                user.save()
                generated = set_temporary_password(user, values["password"] or None)
                assignment = RoleAssignment.objects.create(
                    user=user, group_id=role.group_id, area_level=area.level, area_id=area.id, assigned_by=request.user
                )
                peers.confirm(role, adding=True)
                distributors.role_given(assignment, actor=request.user, via=via(request))
                record(
                    "user.super_admin_created" if peers.is_peer_role(role) else "user.created",
                    actor=request.user, target=user, target_label=user.name,
                    area=assignment.area, via=via(request),
                    data={"role": role.key, "password": "generated" if generated else "set by admin"},
                )
                announce_peer(request, role, user)
        except IntegrityError:
            # Another request took the username, email or mobile between the checks above and the save.
            if User.objects.filter(username=values["username"]).exists():
                raise duplicate(_("This username is taken."), "username") from None
            contact.check_free(email=values["email"], mobile=values["mobile"])
            raise
        return self._respond(user, status_code=status.HTTP_201_CREATED, temporary_password=generated, wrap=True)

    @extend_schema(summary="Change a user's username, name, language or contact details", request=UserUpdateSerializer, responses=UserSerializer)
    @duplicates_as_conflict
    def partial_update(self, request, *args, **kwargs):
        user = self.get_object()
        data = UserUpdateSerializer(user, data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        new_username = data.validated_data.get("username")
        if new_username and new_username != user.username:
            if User.objects.filter(username=new_username).exclude(pk=user.pk).exists():
                raise duplicate(_("This username is taken."), "username")
        new_email, new_mobile = data.validated_data.get("email"), data.validated_data.get("mobile")
        contact.check_free(
            email=new_email if new_email and new_email != user.email else None,
            mobile=new_mobile if new_mobile and new_mobile != user.mobile else None,
            exclude=user,
        )
        before = {name: getattr(user, name) for name in data.validated_data}
        with transaction.atomic():
            data.save()
            changed = changes(before, user)
            if "email" in changed or "mobile" in changed:
                contact.expire_codes(user)  # a code the official asked for earlier would save the old details
                contact.restart_grace(user)  # #19: a new grace period to confirm the new details
            renamed = changed.pop("username", None)
            if renamed:
                # Usernames are not contact details: old and new are kept, so a login under the old name can be
                # explained. Sessions and tokens stay valid; the person signs in with the new name next time.
                record(
                    "user.username_changed", actor=request.user, target=user, target_label=user.name,
                    via=via(request), data=renamed,
                )
            if changed:
                # Only what changed, and email and mobile masked: the audit log never holds them in full.
                record(
                    "user.updated", actor=request.user, target=user, target_label=user.name,
                    via=via(request), data={"changed": changed},
                )
        return self._respond(user)

    def update(self, request, *args, **kwargs):
        return self.partial_update(request, *args, **kwargs)

    @extend_schema(summary="Block a user and end all their sessions", request=BlockSerializer, responses=UserSerializer)
    @action(detail=True, methods=["post"])
    def block(self, request, pk=None):
        user = self.get_object()
        require_action(request.user, "accounts.block_user", user, _("Your role cannot block this user."))
        reason = BlockSerializer(data=request.data)
        reason.is_valid(raise_exception=True)
        if user.is_active:
            held = peers.peer_roles_of(user)
            for role in held:
                peers.check_not_last(role, user)
            # A Distributor's citizens move on (BVTGC-236); a wrong pick answers 400 before anything changes.
            hand_over = distributors.blocking(user, request.data.get(distributors.FIELD), actor=request.user, via=via(request))
            with transaction.atomic():
                for role in held:
                    peers.lock(role)
                block_user(user)
                hand_over()
                for role in held:
                    peers.confirm(role, adding=False)
                record(
                    "user.blocked", actor=request.user, target=user, target_label=user.name, via=via(request),
                    data={"reason": reason.validated_data.get("reason", "")},
                )
        return self._respond(user)

    @extend_schema(summary="Unblock a user", request=None, responses=UserSerializer)
    @action(detail=True, methods=["post"])
    def unblock(self, request, pk=None):
        user = self.get_object()
        require_action(request.user, "accounts.block_user", user, _("Your role cannot unblock this user."))
        if not user.is_active:
            held = peers.peer_roles_of(user)
            for role in held:
                peers.check_room_for_one_more(role, user)
            with transaction.atomic():
                for role in held:
                    peers.lock(role)
                unblock_user(user)
                for role in held:
                    peers.confirm(role, adding=True)
                record("user.unblocked", actor=request.user, target=user, target_label=user.name, via=via(request))
        return self._respond(user)

    @extend_schema(
        summary="Set a new temporary password (generated and shown once when left out); all sessions end",
        request=PasswordResetSerializer,
        responses=CREATED_RESPONSE,
    )
    @action(detail=True, methods=["post"], url_path="reset-password")
    def reset_password(self, request, pk=None):
        user = self.get_object()
        require_action(request.user, "accounts.reset_password", user, _("Your role cannot reset this password."))
        data = PasswordResetSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        chosen = data.validated_data["password"]
        if chosen:
            check_new_password(chosen, user)
        with transaction.atomic():
            generated = set_temporary_password(user, chosen or None)
            revoke_all_sessions(user)
            record(
                "user.password_reset", actor=request.user, target=user, target_label=user.name, via=via(request),
                data={"password": "generated" if generated else "set by admin"},
            )
        return self._respond(user, temporary_password=generated, wrap=True)

    @extend_schema(summary="Unlock a user locked out by failed logins", request=None, responses=UserSerializer)
    @action(detail=True, methods=["post"])
    def unlock(self, request, pk=None):
        user = self.get_object()
        require_action(request.user, "accounts.unlock_user", user, _("Your role cannot unlock this user."))
        with transaction.atomic():
            cleared = lockout.unlock(user)
            record(
                "user.unlocked", actor=request.user, target=user, target_label=user.name, via=via(request),
                data={"attempts_cleared": cleared},
            )
        return self._respond(user)


class RoleAssignmentViewSet(viewsets.GenericViewSet):
    """Assignments of one user the actor may manage."""

    permission_classes = [IsAuthenticated, ManagesUsers]
    serializer_class = RoleAssignmentSerializer

    def get_target_user(self) -> User:
        queryset = authz.manageable_users(self.request.user).prefetch_related(assignments_prefetch())
        return get_object_or_404(queryset, pk=self.kwargs["user_pk"])

    def get_assignment(self, user) -> RoleAssignment:
        return get_object_or_404(RoleAssignment.objects.with_group(), pk=self.kwargs["pk"], user=user)

    def _respond(self, assignment, status_code=status.HTTP_200_OK):
        assignment = RoleAssignment.objects.with_group().get(pk=assignment.pk)
        return Response(RoleAssignmentSerializer(assignment, context=self.get_serializer_context()).data, status=status_code)

    @extend_schema(summary="Give a user another role", request=RoleAssignmentCreateSerializer, responses={201: RoleAssignmentSerializer})
    def create(self, request, user_pk=None):
        user = self.get_target_user()
        data = RoleAssignmentCreateSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        role, area = data.validated_data["role"], data.validated_data["area"]
        check_assignment_allowed(request.user, role, area)
        check_giving_peer_role(request, role, data.validated_data["current_password"], user)
        try:
            with transaction.atomic():
                peers.lock(role)
                assignment = RoleAssignment.objects.create(
                    user=user, group_id=role.group_id, area_level=area.level, area_id=area.id, assigned_by=request.user
                )
                peers.confirm(role, adding=True)
                distributors.role_given(assignment, actor=request.user, via=via(request))
                record(
                    "user.super_admin_role_added" if peers.is_peer_role(role) else "user.assignment_added",
                    actor=request.user, target=user, target_label=user.name,
                    area=area, via=via(request), data={"role": role.key},
                )
                announce_peer(request, role, user)
        except IntegrityError:
            raise duplicate(_("The user already has this role in this area."), "role") from None
        return self._respond(assignment, status.HTTP_201_CREATED)

    @extend_schema(
        summary="Move an assignment to another area, or switch it off and on",
        request=RoleAssignmentUpdateSerializer,
        responses=RoleAssignmentSerializer,
    )
    def partial_update(self, request, user_pk=None, pk=None):
        user = self.get_target_user()
        assignment = self.get_assignment(user)
        data = RoleAssignmentUpdateSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        role = authz.role_info(assignment.group.role_group)
        fields = []
        audit = {"role": role.key}
        area = data.validated_data.get("area")
        old_area, was_active = assignment.area, assignment.is_active
        serves = distributors.serves_citizens(assignment.group_id, assignment.area_level)
        leaves = serves and was_active and (
            (area is not None and area != old_area) or data.validated_data.get("is_active") is False
        )
        # BVTGC-236: checked before any change, so a wrong pick changes nothing.
        move_to = distributors.check_target(request.data.get(distributors.FIELD), old_area.id, user) if leaves else None
        if area is not None:
            check_assignment_allowed(request.user, role, area)
            require_action(request.user, "accounts.reassign_user", user, _("Your role cannot move this user."))
            if area != assignment.area:
                audit.update({"from": [assignment.area_level, assignment.area_id], "to": [area.level, area.id]})
                assignment.area_level, assignment.area_id = area.level, area.id
                fields += ["area_level", "area_id"]
        if "is_active" in data.validated_data and data.validated_data["is_active"] != assignment.is_active:
            if data.validated_data["is_active"]:
                peers.check_room_for_one_more(role, user)
            else:
                peers.check_not_last(role, user)
            assignment.is_active = data.validated_data["is_active"]
            audit["is_active"] = assignment.is_active
            fields.append("is_active")
        if fields:
            try:
                with transaction.atomic():
                    if "is_active" in fields:
                        peers.lock(role)
                    assignment.save(update_fields=fields)
                    if "is_active" in fields:
                        peers.confirm(role, adding=assignment.is_active)
                    if leaves:
                        distributors.hand_over(user, old_area.id, move_to, actor=request.user, via=via(request))
                    if serves or distributors.serves_citizens(assignment.group_id, assignment.area_level):
                        distributors.role_given(assignment, actor=request.user, via=via(request))
                    action_name = "user.reassigned" if "area_id" in fields else "user.assignment_changed"
                    if peers.is_peer_role(role) and "is_active" in fields:
                        action_name = "user.super_admin_role_added" if assignment.is_active else "user.super_admin_role_removed"
                    record(
                        action_name, actor=request.user, target=user, target_label=user.name,
                        area=assignment.area, via=via(request), data=audit,
                    )
            except IntegrityError:
                raise duplicate(_("The user already has this role in this area."), "area") from None
        return self._respond(assignment)

    @extend_schema(summary="Remove an assignment", responses={204: None})
    def destroy(self, request, user_pk=None, pk=None):
        user = self.get_target_user()
        assignment = self.get_assignment(user)
        role = authz.role_info(assignment.group.role_group)
        if assignment.is_active:
            peers.check_not_last(role, user)
        leaves = assignment.is_active and distributors.serves_citizens(assignment.group_id, assignment.area_level)
        # BVTGC-236: DELETE has no body, so the pick comes as a query parameter; checked before the removal.
        move_to = distributors.check_target(request.query_params.get(distributors.FIELD), assignment.area_id, user) if leaves else None
        with transaction.atomic():
            peers.lock(role)
            assignment.delete()
            if leaves:
                distributors.hand_over(user, assignment.area_id, move_to, actor=request.user, via=via(request))
            peers.confirm(role, adding=False)
            record(
                "user.super_admin_role_removed" if peers.is_peer_role(role) else "user.assignment_removed",
                actor=request.user, target=user, target_label=user.name,
                area=assignment.area, via=via(request), data={"role": role.key},
            )
        return Response(status=status.HTTP_204_NO_CONTENT)
