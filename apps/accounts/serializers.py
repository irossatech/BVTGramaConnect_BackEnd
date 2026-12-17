import re

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field, inline_serializer
from rest_framework import serializers

from apps.audit.masking import mask_email
from apps.geography.areas import AreaDescriber, AreaRef, ancestries
from apps.geography.models import AreaLevel
from grama.params import DbIdField

from . import authz
from .models import (
    Language, RoleAssignment, RoleGroup, User, mobile_validator, normalize_login, normalize_username, username_validator,
)


def normalize_mobile(value: str) -> str:
    """Accept "+91 98765 43210", "098765 43210" and similar; keep the 10 digits."""
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


class MobileField(serializers.CharField):
    def __init__(self, **kwargs):
        kwargs.setdefault("max_length", 20)
        super().__init__(**kwargs)
        self.validators.append(mobile_validator)

    def to_internal_value(self, data):
        return normalize_mobile(super().to_internal_value(data))


@extend_schema_field(serializers.CharField(help_text="Role key, for example PANCHAYAT_MEMBER."))
class RoleField(serializers.Field):
    """A role key (DISTRICT_ADMIN, ...) in, the matching authz.RoleInfo out."""

    default_error_messages = {"unknown": _("Unknown role.")}

    def to_internal_value(self, data):
        if not isinstance(data, str) or len(data) > 20:
            self.fail("unknown")
        row = RoleGroup.objects.select_related("group").filter(key=data.strip().upper()).first()
        if row is None:
            self.fail("unknown")
        return authz.role_info(row)

    def to_representation(self, value):
        return getattr(value, "key", value)


# --- Areas ----------------------------------------------------------------------


class AreaInputSerializer(serializers.Serializer):
    level = serializers.ChoiceField(choices=AreaLevel.choices)
    id = DbIdField()

    def to_internal_value(self, data):
        values = super().to_internal_value(data)
        return AreaRef(values["level"], values["id"])


class AreaOutputSerializer(serializers.Serializer):
    level = serializers.CharField()
    id = serializers.IntegerField()
    name = serializers.CharField()
    path = serializers.CharField()


def describer_from(context) -> AreaDescriber:
    describer = context.get("describer")
    if describer is None:
        describer = AreaDescriber()
        context["describer"] = describer
    return describer


#: Context key: {AreaRef: {level: id}} for the areas of the user's own assignments (GET /me only).
AREA_PARENTS = "area_parents"


def describe_area(context, ref: AreaRef) -> dict | None:
    """The Area object; in GET /me also "parents", the ids of the areas above it, e.g. {"STATE": 1,
    "DISTRICT": 7} for a mandal, so the app's "Who will see it" picker opens at the official's own
    district and mandal (2026-11-19). Other endpoints leave it out: lists stay small on 2G."""
    area = describer_from(context).describe(ref)
    parents = context.get(AREA_PARENTS)
    if area is None or parents is None or ref not in parents:
        return area
    above = {str(level): area_id for level, area_id in parents[ref].items() if level != ref.level}
    return {**area, "parents": above}


class GroupBriefSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()


class RoleAssignmentSerializer(serializers.ModelSerializer):
    """One assignment. "role" is the group key, kept for older clients next to "group"."""

    role = serializers.SerializerMethodField()
    group = serializers.SerializerMethodField()
    area = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField(source="assigned_at", read_only=True)
    #: A Distributor assignment's citizens in that village, on GET /users/{id}/ only (BVTGC-236); else null.
    citizens = serializers.SerializerMethodField()

    class Meta:
        model = RoleAssignment
        fields = ["id", "role", "group", "area", "is_active", "assigned_at", "created_at", "citizens"]

    def get_citizens(self, obj) -> int | None:
        return self.context.get("citizen_counts", {}).get(obj.pk)

    def get_role(self, obj) -> str:
        return obj.group.role_group.key

    @extend_schema_field(GroupBriefSerializer)
    def get_group(self, obj) -> dict:
        return {"key": obj.group.role_group.key, "name": obj.group.name}

    @extend_schema_field(AreaOutputSerializer)
    def get_area(self, obj):
        return describe_area(self.context, obj.area)


def prime_describer(context, users) -> None:
    """Load the names of every assignment area on a page in a few queries."""
    refs = [ra.area for user in users for ra in user.role_assignments.all()]
    describer_from(context).prime(refs)


# --- The logged-in official ---------------------------------------------------------


class CapabilitiesSerializer(serializers.Serializer):
    can_post = serializers.BooleanField()
    can_review = serializers.BooleanField()
    can_manage_users = serializers.BooleanField()
    manageable_roles = serializers.ListField(child=serializers.CharField())
    is_super_admin = serializers.BooleanField()


class RulesSerializer(serializers.Serializer):
    admin_posts_auto_publish = serializers.BooleanField()
    super_admin_can_post = serializers.BooleanField()
    max_photos_per_post = serializers.IntegerField()
    video_enabled = serializers.BooleanField()
    console_idle_minutes = serializers.IntegerField()


class MeGroupSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    level = serializers.CharField()
    rank = serializers.IntegerField()


class AreaPermissionsSerializer(serializers.Serializer):
    area = AreaOutputSerializer()
    permissions = serializers.ListField(child=serializers.CharField())


def capabilities(user) -> dict:
    """Deprecated summary for the mobile app; new code reads `permissions`."""
    user_grants = authz.grants(user, pending_change_ok=True)
    held = {perm for grant in user_grants for perm in grant.permissions}
    manageable = [
        role.key
        for role in authz.roles().values()
        if role.manage_permission
        # authz.outranks: the rule every permission check uses, so a Super Admin's peers count (BVTGC-76).
        and any(role.manage_permission in g.permissions and authz.outranks(g.rank, role) for g in user_grants)
    ]
    return {
        "can_post": "posts.create_post" in held,
        "can_review": "posts.review_post" in held,
        "can_manage_users": bool(manageable),
        "manageable_roles": manageable,
        "is_super_admin": any(g.platform_wide for g in user_grants),
    }


class MeSerializer(serializers.ModelSerializer):
    """GET /me. groups, assignments and permissions only show or hide UI; the server checks every call."""

    groups = serializers.SerializerMethodField()
    assignments = serializers.SerializerMethodField()
    role_assignments = serializers.SerializerMethodField()
    permissions = serializers.SerializerMethodField()
    permissions_by_area = serializers.SerializerMethodField()
    capabilities = serializers.SerializerMethodField()
    rules = serializers.SerializerMethodField()
    status = serializers.CharField(read_only=True)
    # Official wallet (lead's decision of 2026-12-10; contract section 2, Me).
    email_verified = serializers.SerializerMethodField()
    contact_required = serializers.BooleanField(read_only=True)
    wallet = serializers.SerializerMethodField()
    wallet_needs_app = serializers.SerializerMethodField()
    contact_due_at = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "name",
            "name_te",
            "mobile",
            "email",
            "email_verified",
            "contact_required",
            "wallet",
            "wallet_needs_app",
            "contact_due_at",
            "preferred_language",
            "is_active",
            "status",
            "must_change_password",
            "groups",
            "assignments",
            "role_assignments",
            "permissions",
            "permissions_by_area",
            "capabilities",
            "rules",
        ]

    def get_email_verified(self, obj) -> bool:
        return obj.email_verified_at is not None

    @extend_schema_field(
        inline_serializer("MeWallet", {"referral_code": serializers.CharField(), "invite_url": serializers.CharField(allow_null=True)}, allow_null=True)
    )
    def get_wallet(self, obj):
        """The official's referral code and invite link, once the email is confirmed and the phone ID recorded (#23),
        while the wallet is on."""
        from apps.citizens.services_account import wallet_enabled

        from .contact import wallet_open

        if not wallet_open(obj) or not wallet_enabled():
            return None
        from apps.posts.sharing import invite_url

        base = invite_url()
        return {"referral_code": obj.referral_code, "invite_url": f"{base}?ref={obj.referral_code}" if base else None}

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_contact_due_at(self, obj):
        """#19: until when the official may keep working without confirming; null when nothing is due."""
        from .contact import contact_due_at

        return contact_due_at(obj)

    def get_wallet_needs_app(self, obj) -> bool:
        """True while the details are confirmed but the wallet waits for the Android app's phone ID (#23)."""
        from apps.citizens.services_account import wallet_enabled

        from .contact import wallet_needs_app

        return wallet_needs_app(obj) and wallet_enabled()

    def _assignments(self, obj):
        rows = getattr(obj, "_me_assignments", None)
        if rows is None:
            rows = list(obj.role_assignments.select_related("group__role_group").order_by("assigned_at"))
            obj._me_assignments = rows
            describer_from(self.context).prime([row.area for row in rows])
            # The ids above each assignment's area (one query per level): "parents" in assignments and
            # role_assignments. Not in permissions_by_area, which stays as it was.
            self.context[AREA_PARENTS] = ancestries([row.area for row in rows])
        return rows

    @extend_schema_field(MeGroupSerializer(many=True))
    def get_groups(self, obj):
        seen = {}
        for grant in authz.grants(obj, pending_change_ok=True):
            seen.setdefault(grant.key, {"key": grant.key, "name": grant.name, "level": grant.level, "rank": grant.rank})
        return sorted(seen.values(), key=lambda row: row["rank"])

    @extend_schema_field(serializers.ListField(child=serializers.DictField()))
    def get_assignments(self, obj):
        describer = describer_from(self.context)
        return [
            {
                "id": str(row.id),
                "group": {"key": row.group.role_group.key, "name": row.group.name},
                "area": describe_area(self.context, row.area),
                "is_active": row.is_active,
            }
            for row in self._assignments(obj)
            if getattr(row.group, "role_group", None) is not None
        ]

    @extend_schema_field(RoleAssignmentSerializer(many=True))
    def get_role_assignments(self, obj):
        rows = [row for row in self._assignments(obj) if row.is_active]
        return RoleAssignmentSerializer(rows, many=True, context=self.context).data

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_permissions(self, obj):
        return authz.permissions(obj, pending_change_ok=True)

    @extend_schema_field(AreaPermissionsSerializer(many=True))
    def get_permissions_by_area(self, obj):
        describer = describer_from(self.context)
        pairs = authz.permissions_by_area(obj, pending_change_ok=True)
        describer.prime([area for area, _perms in pairs])
        return [{"area": describer.describe(area), "permissions": perms} for area, perms in pairs]

    @extend_schema_field(CapabilitiesSerializer)
    def get_capabilities(self, obj):
        return capabilities(obj)

    @extend_schema_field(RulesSerializer)
    def get_rules(self, obj):
        return {
            "admin_posts_auto_publish": settings.ADMIN_POSTS_AUTO_PUBLISH,
            "super_admin_can_post": settings.SUPER_ADMIN_CAN_POST,
            "max_photos_per_post": settings.MAX_PHOTOS_PER_POST,
            "video_enabled": settings.VIDEO_POSTS_ENABLED,
            # The console signs out after this many idle minutes, the same as the server (BVTGC-72).
            "console_idle_minutes": settings.CONSOLE_SESSION_IDLE_MINUTES,
        }


class MeUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["name", "name_te", "preferred_language"]


# --- Password login -------------------------------------------------------------------


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150, help_text=_("Username; case does not matter."))
    password = serializers.CharField(max_length=128, trim_whitespace=False, style={"input_type": "password"})


class PasswordChangeSerializer(serializers.Serializer):
    current_password = serializers.CharField(max_length=128, trim_whitespace=False, style={"input_type": "password"})
    new_password = serializers.CharField(max_length=128, trim_whitespace=False, style={"input_type": "password"})


class TokenPairSerializer(serializers.Serializer):
    access = serializers.CharField()
    refresh = serializers.CharField()


class LoginResponseSerializer(TokenPairSerializer):
    user = MeSerializer()


class RefreshSerializer(serializers.Serializer):
    refresh = serializers.CharField()


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField(required=False)
    all_devices = serializers.BooleanField(default=False)


# --- User management -------------------------------------------------------------------


class UserBriefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


#: allowed_actions: the permission each action needs on the user (None: managing them is enough).
USER_ACTIONS = [
    ("edit", None),
    ("block", "accounts.block_user"),
    ("reset_password", "accounts.reset_password"),
    ("unlock", "accounts.unlock_user"),
    ("add_assignment", None),
    ("reassign", "accounts.reassign_user"),
    ("remove_assignment", None),
]


def user_actions(actor, user, *, locked: bool, can_add_roles: bool) -> list[str]:
    actions = []
    for name, perm in USER_ACTIONS:
        if name == "unlock" and not locked:
            continue
        if name == "add_assignment" and not can_add_roles:
            continue
        if not authz.can_act_on(actor, perm, user):
            continue
        if name == "block":
            name = "block" if user.is_active else "unblock"
        actions.append(name)
    return actions


#: Context key: list rows without the full mobile and email (GET /users/?contact=0, BVTGC-75).
HIDE_CONTACT = "hide_contact"


class UserSerializer(serializers.ModelSerializer):
    role_assignments = RoleAssignmentSerializer(many=True, read_only=True)
    last_login_at = serializers.DateTimeField(source="last_login", read_only=True)
    created_by = UserBriefSerializer(read_only=True)
    status = serializers.CharField(read_only=True)
    locked_out = serializers.SerializerMethodField()
    allowed_actions = serializers.SerializerMethodField()
    #: For lists: enough to recognise the number and address without sending them (audit CROSS-PII-002).
    mobile_last4 = serializers.SerializerMethodField()
    email_masked = serializers.SerializerMethodField()
    #: True while the official still has to add or confirm their email and mobile (and so can do nothing else).
    contact_required = serializers.BooleanField(read_only=True)

    class Meta:
        model = User
        fields = [
            "id",
            "username",
            "email",
            "name",
            "name_te",
            "mobile",
            "mobile_last4",
            "email_masked",
            "contact_required",
            "is_active",
            "status",
            "preferred_language",
            "must_change_password",
            "role_assignments",
            "last_login_at",
            "created_at",
            "created_by",
            "locked_out",
            "allowed_actions",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.context.get(HIDE_CONTACT):
            # The keys are left out, not emptied, so a client cannot mistake them for "no mobile".
            data.pop("mobile", None)
            data.pop("email", None)
        return data

    def get_mobile_last4(self, obj) -> str:
        return (obj.mobile or "")[-4:]

    def get_email_masked(self, obj) -> str:
        return mask_email(obj.email) if obj.email else ""

    def get_locked_out(self, obj) -> bool:
        return obj.username in self.context.get("locked_usernames", set())

    def get_allowed_actions(self, obj) -> list[str]:
        request = self.context.get("request")
        actor = getattr(request, "user", None)
        if actor is None:
            return []
        can_add = self.context.get("can_add_roles")
        if can_add is None:
            can_add = self.context["can_add_roles"] = bool(authz.assignable_roles(actor))
        return user_actions(actor, obj, locked=self.get_locked_out(obj), can_add_roles=can_add)


class UserCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=150)
    name_te = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    username = serializers.CharField(max_length=150, help_text=_("Login name; stored in lower case."))
    # Required since the official wallet (lead's decision of 2026-12-10, OFR-1).
    email = serializers.EmailField(max_length=254)
    mobile = MobileField()
    preferred_language = serializers.ChoiceField(choices=Language.choices, default=Language.TELUGU)
    role = RoleField()
    area = AreaInputSerializer()
    password = serializers.CharField(
        max_length=128, required=False, allow_blank=True, trim_whitespace=False, default="",
        help_text=_("Temporary password. Leave out to have one generated and shown once."),
    )
    current_password = serializers.CharField(
        max_length=128, required=False, allow_blank=True, trim_whitespace=False, default="",
        style={"input_type": "password"},
        help_text=_("Your own password. Required only when the role is SUPER_ADMIN."),
    )

    def validate_name(self, value):
        value = " ".join(value.split())
        if not value:
            raise serializers.ValidationError(_("Enter a name."))
        return value

    def validate_username(self, value):
        return clean_username(value)

    def validate_email(self, value):
        value = normalize_login(value)
        if not value:
            raise serializers.ValidationError(_("Enter an email address."))
        return value

    def validate_mobile(self, value):
        if not value:
            raise serializers.ValidationError(_("Enter a mobile number."))
        return value


def clean_username(value) -> str:
    """normalize_username, then the username rule (spaces between words allowed, 2026-11-17)."""
    value = normalize_username(value)
    try:
        username_validator(value)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(list(exc.messages)) from None
    return value


class UserUpdateSerializer(serializers.ModelSerializer):
    # Declared here, not taken from the model, so the name is normalised before the view checks
    # that nobody else has it (409 duplicate, as on create).
    username = serializers.CharField(max_length=200, required=False, trim_whitespace=False)

    class Meta:
        model = User
        fields = ["username", "name", "name_te", "preferred_language", "email", "mobile"]
        extra_kwargs = {"email": {"required": False}, "mobile": {"required": False}}

    def validate_username(self, value):
        return clean_username(value)

    def validate_email(self, value):
        value = normalize_login(value)
        if not value:
            raise serializers.ValidationError(_("Enter an email address."))
        return value

    def validate_mobile(self, value):
        if not value:
            raise serializers.ValidationError(_("Enter a mobile number."))
        return value


class PasswordResetSerializer(serializers.Serializer):
    password = serializers.CharField(
        max_length=128, required=False, allow_blank=True, trim_whitespace=False, default="",
        help_text=_("New temporary password. Leave out to have one generated and shown once."),
    )


class BlockSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True)


class RoleAssignmentCreateSerializer(serializers.Serializer):
    role = RoleField()
    area = AreaInputSerializer()
    current_password = serializers.CharField(
        max_length=128, required=False, allow_blank=True, trim_whitespace=False, default="",
        style={"input_type": "password"},
        help_text=_("Your own password. Required only when the role is SUPER_ADMIN."),
    )


class RoleAssignmentUpdateSerializer(serializers.Serializer):
    area = AreaInputSerializer(required=False)
    is_active = serializers.BooleanField(required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError({"area": [_("Give a new area or is_active.")]})
        return attrs


class UserCountsSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    active = serializers.IntegerField()
    blocked = serializers.IntegerField()
    by_role = serializers.DictField(child=serializers.IntegerField())
    #: Officials who still have to add or confirm their email and mobile (testing round, 2026-12-11).
    contact_not_confirmed = serializers.IntegerField()
