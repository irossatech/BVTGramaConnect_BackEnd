"""The role matrix: which Django group gets which permission. The one place it is written down.

The five official groups, plus CITIZEN: the group of a citizen's optional wallet account (BVTGC-106).
A citizen account is never an official: it holds only wallet.use_wallet, nobody can give its group
through the API (manage_permission None), and the officials' login, screens and lists refuse it
(authz.is_citizen_account). Every official group holds accounts.use_official_api; CITIZEN does not.
Every official group also holds wallet.use_wallet since officials have wallets (2026-12-10); the
citizen-only endpoints check for a citizen account as well (permissions.IsCitizenAccount).

Each official's access comes from their role assignments: one group (a role)
in one area. A group's permissions apply only inside the assignment's area and
the areas below it (State > District > Mandal > Village); apps/accounts/authz.py
does that check. A platform-wide group (Super Admin) covers every area.

`python manage.py sync_role_permissions` makes the database match this dict.
`migrate` runs the same sync at the end, so a deploy always applies it.
Nothing else in the code may test a group's name or key; code asks for a
permission instead (authz.can(user, "posts.publish_post", area)).

Fields:
- name, name_te: the Django group name and its Telugu label.
- level: the area level the group is assigned at.
- rank: 0 is the highest. An admin may only assign, block, reset or unlock
  people whose groups rank strictly below their own. The one exception is a
  platform-wide group: its holders also manage each other (peers), so a Super
  Admin may make, block or reset another Super Admin (plan of 2026-11-06), with
  the extra rules in apps/accounts/peers.py.
- platform_wide: the assignment covers every area, whatever area it names.
- manage_permission: the permission an admin needs to give this group to
  someone (None: nobody can give it through the API).
- permissions: "app_label.codename" strings.
- requires_setting: permissions the group gets only while a Django setting is
  true. Checked by the sync and again on every request.
- password_min_length: the shortest password a holder may choose: 12 for
  every role since 2026-11-19 (it was 12 for admins and 8 for Panchayat
  members, security gap G12 of 2026-11-03). Kept per role so a role could
  differ again. Someone holding several roles needs the longest. Generated
  temporary passwords are 12 characters, so no value may exceed 12.

To add a permission: add it to a model's Meta.permissions (and a migration),
list it here for the groups that need it, run sync_role_permissions, and ask
for it in code with authz.can() or HasPerm. docs/authorization.md has the steps.
"""

POSTING = ["posts.create_post", "posts.submit_post"]
REVIEWING = [
    "posts.review_post",
    "posts.publish_post",
    "posts.recheck_post",
    "posts.discard_post",
    "posts.takedown_post",
    "posts.reverse_decision",
    "posts.view_review_queue",
    "posts.mark_urgent",
]
USER_ACTIONS = [
    "accounts.block_user",
    "accounts.reset_password",
    "accounts.reassign_user",
    "accounts.unlock_user",
]
# Important numbers citizens call (docs/api-contract.md, section 14): every official, in their own
# area; Panchayat members too (decision C1). Statewide helplines need a STATE area, so only the Super Admin.
CONTACTS = ["contacts.manage_contact"]
# Citizens' service requests (docs/api-contract.md, section 16): admins see and handle those of
# their area; a Panchayat member sees only those assigned to them and moves them on.
SERVICE_REQUESTS_VIEW = ["service_requests.view_service_requests"]
SERVICE_REQUESTS = [*SERVICE_REQUESTS_VIEW, "service_requests.manage_service_requests"]
# Product requests (BVTGC-248): the village's Distributor sees and handles those assigned to them; the Super Admin
# sees every one. District, Mandal and Village Admins and Panchayat members do not see them.
PRODUCT_REQUESTS_VIEW = ["service_requests.view_product_requests"]
PRODUCT_REQUESTS = [*PRODUCT_REQUESTS_VIEW, "service_requests.manage_product_requests"]
# Bills & Recharges (BVTGC-260): sending a recharge in one's own area, for the Distributor and District, Mandal and
# Village Admins; the app shows them the Home row. Not bills.make_recharge, which marks the village's Distributor
# (citizens, product requests, referral points). Recharges themselves wait for the owner (2026-12-16).
RECHARGES = ["bills.send_recharge"]
# Every official holds it, and no citizen account does: "any official role" (BVTGC-121). Since the official
# wallet (lead's decision of 2026-12-10, OW5) every official also uses their own wallet, as citizens do.
OFFICIAL = ["accounts.use_official_api", "wallet.use_wallet"]
# The Super Admin's citizen wallet tools (docs/api-contract.md, section 21; BVTGC-106).
WALLET_ADMIN = [
    "accounts.manage_citizen_accounts",
    "wallet.view_wallets",
    "wallet.adjust_points",
    "wallet.review_referrals",
]
PLATFORM_ADMIN = [
    "accounts.manage_groups",
    "geography.manage_master_data",
    "audit.view_audit_log",
    "audit.export_audit_log",
    "web_admin.access_web_console",
    "web_admin.view_dashboard",
    "web_admin.view_reports",
    "notifications.manage_templates",
    "web_public.manage_contact_messages",
    "contacts.manage_contact_types",
    "posts.manage_categories",
    "posts.manage_settings",
    # Home banner ads (docs/api-contract.md, section 17).
    "ads.manage_ad",
    # The services citizens ask for (docs/api-contract.md, section 16).
    "service_requests.manage_services",
    # Bills and recharges on Home (docs/api-contract.md, section 18).
    "bills.manage_bills",
    *WALLET_ADMIN,
]

# Every official, Panchayat members included (decision of 2026-11-19; was 8 for members).
PASSWORD_MIN_LENGTH = 12

ROLE_GROUPS: dict[str, dict] = {
    "SUPER_ADMIN": {
        "name": "Super Admin",
        "name_te": "సూపర్ అడ్మిన్",
        "level": "STATE",
        "rank": 0,
        "platform_wide": True,
        # The first Super Admin is made on the server (create_super_admin); after that a Super Admin
        # may give the role to someone else, confirming with their own password (peers.py).
        "manage_permission": "accounts.manage_super_admin",
        "password_min_length": PASSWORD_MIN_LENGTH,
        "permissions": [
            *POSTING,
            *REVIEWING,
            "accounts.manage_super_admin",
            # Citizen posts (docs/api-contract.md, section 15): only the Super Admin blocks or unblocks
            # a citizen's phone and discards all its pending posts (lead's decision of 2026-10-27).
            "posts.block_citizen",
            "posts.view_stats",
            "accounts.manage_district_admin",
            "accounts.manage_mandal_admin",
            "accounts.manage_village_admin",
            "accounts.manage_panchayat_member",
            # Only the Super Admin gives the Distributor role (owner's decision of 2026-12-16).
            "accounts.manage_distributor",
            *USER_ACTIONS,
            *CONTACTS,
            *SERVICE_REQUESTS,
            *PRODUCT_REQUESTS,
            *PLATFORM_ADMIN,
            *OFFICIAL,
        ],
        # CLAUDE.md "Configurable rules": the Super Admin posts only when this is on.
        "requires_setting": {perm: "SUPER_ADMIN_CAN_POST" for perm in POSTING},
    },
    "DISTRICT_ADMIN": {
        "name": "District Admin",
        "name_te": "జిల్లా అడ్మిన్",
        "level": "DISTRICT",
        "rank": 1,
        "platform_wide": False,
        "manage_permission": "accounts.manage_district_admin",
        "password_min_length": PASSWORD_MIN_LENGTH,
        "permissions": [
            *POSTING,
            *REVIEWING,
            "posts.view_stats",
            "accounts.manage_mandal_admin",
            "accounts.manage_village_admin",
            "accounts.manage_panchayat_member",
            *USER_ACTIONS,
            *CONTACTS,
            *SERVICE_REQUESTS,
            *RECHARGES,
            *OFFICIAL,
        ],
    },
    "MANDAL_ADMIN": {
        "name": "Mandal Admin",
        "name_te": "మండల అడ్మిన్",
        "level": "MANDAL",
        "rank": 2,
        "platform_wide": False,
        "manage_permission": "accounts.manage_mandal_admin",
        "password_min_length": PASSWORD_MIN_LENGTH,
        "permissions": [
            *POSTING,
            *REVIEWING,
            "posts.view_stats",
            "accounts.manage_village_admin",
            "accounts.manage_panchayat_member",
            *USER_ACTIONS,
            *CONTACTS,
            *SERVICE_REQUESTS,
            *RECHARGES,
            *OFFICIAL,
        ],
    },
    "VILLAGE_ADMIN": {
        "name": "Village Admin",
        "name_te": "గ్రామ అడ్మిన్",
        "level": "VILLAGE",
        "rank": 3,
        "platform_wide": False,
        "manage_permission": "accounts.manage_village_admin",
        "password_min_length": PASSWORD_MIN_LENGTH,
        "permissions": [
            *POSTING,
            *REVIEWING,
            "posts.view_stats",
            "accounts.manage_panchayat_member",
            *USER_ACTIONS,
            *CONTACTS,
            *SERVICE_REQUESTS,
            *RECHARGES,
            *OFFICIAL,
        ],
    },
    "PANCHAYAT_MEMBER": {
        "name": "Panchayat Member",
        "name_te": "పంచాయతీ సభ్యుడు",
        "level": "VILLAGE",
        "rank": 4,
        "platform_wide": False,
        "manage_permission": "accounts.manage_panchayat_member",
        "password_min_length": PASSWORD_MIN_LENGTH,
        # Their posts wait for review: they lack publish_post (posts/services.py).
        # takedown_post added 2026-11-17: Panchayat members may take down citizen posts and their own.
        "permissions": [
            *POSTING, "posts.takedown_post", "posts.view_stats", *CONTACTS, *SERVICE_REQUESTS_VIEW, *OFFICIAL,
        ],
    },
    "DISTRIBUTOR": {
        # Owner's decisions of 2026-12-16, one village per assignment since 2026-12-17 (owner); Home and Bills & Recharges only: no posting,
        # reviewing, users, service requests or important numbers; the product requests assigned to them (BVTGC-248).
        # Login, /me, the inbox, the email and mobile step
        # and the wallet as every official (OFFICIAL). Only the Super Admin holds manage_distributor, so only the
        # Super Admin gives the role, blocks, resets or unlocks a Distributor, whatever the rank.
        "name": "Distributor",
        "name_te": "డిస్ట్రిబ్యూటర్",
        "level": "VILLAGE",
        "rank": 5,
        "platform_wide": False,
        "manage_permission": "accounts.manage_distributor",
        "password_min_length": PASSWORD_MIN_LENGTH,
        "permissions": [*OFFICIAL, "bills.make_recharge", *RECHARGES, *PRODUCT_REQUESTS_VIEW],
    },
    "CITIZEN": {
        # A citizen's wallet account (BVTGC-106): given at sign-up for the village chosen in the app,
        # never through users/ (manage_permission None), and never an official. The key is the
        # posted_as_role citizen posts already carry (posts.models.CITIZEN_ROLE).
        "name": "Citizen",
        "name_te": "పౌరుడు",
        "level": "VILLAGE",
        "rank": 6,
        "platform_wide": False,
        "manage_permission": None,
        # No password rule from the roles: citizens have their own (apps/citizens/passwords.py, D15).
        "password_min_length": 0,
        "permissions": ["wallet.use_wallet"],
    },
}

#: Every permission the dict uses, for the tests and the docs table.
ALL_PERMISSIONS: list[str] = sorted({perm for spec in ROLE_GROUPS.values() for perm in spec["permissions"]})
