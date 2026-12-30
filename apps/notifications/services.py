"""Who hears about what, and in which words.

- Citizens: one push to the FCM topic of the post's target area when it is
  published. A district post reaches every village in the district, because
  each citizen's app subscribes to its village, mandal, district and state topics.
- Reviewers: inbox item + push when a post in their area waits for review:
  everyone holding posts.review_post through an assignment at the post's
  target area or an area above it. Platform-wide groups (Super Admin) are not
  pinged for every post; they see the queue in the console and get
  escalations that reach state level.
- Reviewers one level up: inbox item + push when a post is escalated.
- The author: inbox item + push when a reviewer publishes, sends back,
  discards or takes down their post. A citizen post's phone gets the same
  push, without an inbox item (tell_citizen).

Texts come from NotificationTemplate (editable in the console), rendered in
each recipient's preferred language. Topic pushes use the post's own language,
because the post itself exists only in that language.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.utils import translation
from django.utils.translation import gettext
from django_q.tasks import async_task

from apps.accounts import authz
from apps.accounts.models import User
from apps.geography.areas import DEPTH, AreaDescriber, AreaRef, ancestries, ancestry
from apps.geography.models import AreaLevel

from .models import Notification, NotificationKind, NotificationTemplate
from .push import topic_for
from .templates_data import BY_KEY

logger = logging.getLogger("grama.notifications")

REVIEW = "posts.review_post"
NEXT_LEVEL_UP = {AreaLevel.VILLAGE: AreaLevel.MANDAL, AreaLevel.MANDAL: AreaLevel.DISTRICT,
                 AreaLevel.DISTRICT: AreaLevel.STATE, AreaLevel.STATE: None}


class _Blank(dict):
    def __missing__(self, key):
        return ""


def render(key: str, language: str, **values) -> str:
    template = NotificationTemplate.objects.filter(key=key).first()
    if template is not None:
        text = template.text(language)
    else:
        default = BY_KEY[key]
        text = default["text_te"] if (language or "te").startswith("te") else default["text_en"]
    return text.format_map(_Blank({k: "" if v is None else v for k, v in values.items()}))


def admins_over(post_target, *, levels=None, include_super_admins=False):
    """Active reviewers assigned at the target or an area above it, optionally only at some levels.

    Platform-wide reviewers (Super Admin) only with include_super_admins.
    """
    chain = ancestry(post_target)
    areas = [AreaRef(level, area_id) for level, area_id in chain.items() if levels is None or level in levels]
    users = authz.holders(REVIEW, areas, platform_wide=False) if areas else User.objects.none()
    if include_super_admins:
        users = users | authz.holders(REVIEW, platform_wide=True)
    return users.distinct()


def admins_over_targets(at: dict[AreaRef, set[str] | None], *, include_super_admins=False):
    """admins_over() for many areas at once: {area: levels or None for all} -> one user query.

    Ancestry is loaded with one query per level, so a post for 200 areas costs the same as one.
    """
    chains = ancestries(at)
    areas = {
        AreaRef(level, area_id)
        for ref, levels in at.items()
        for level, area_id in chains[ref].items()
        if levels is None or level in levels
    }
    users = authz.holders(REVIEW, areas, platform_wide=False) if areas else User.objects.none()
    if include_super_admins:
        users = users | authz.holders(REVIEW, platform_wide=True)
    return users.distinct()


def reviewers_for(post):
    """The admins over any of the post's areas. The Super Admin sees the queue instead of a ping, except
    for a post to Everyone, which only platform-wide reviewers can review."""
    refs = post.target_refs
    everyone = any(ref.level == AreaLevel.STATE for ref in refs)
    return admins_over_targets(dict.fromkeys(refs), include_super_admins=everyone).exclude(pk=post.author_id)


def _no_category(language: str) -> str:
    """The word used for {category} when the post's category was deleted (2026-12-30): "Tenali: new post"."""
    with translation.override(language or "te"):
        return gettext("post")


def _values(post, language: str, **extra) -> dict:
    area = AreaDescriber(language).describe(post.target)
    return {
        "title": post.title,
        "area": area["name"] if area else "",
        "category": post.category.display_name(language) if post.category else _no_category(language),
        **extra,
    }


def _push_data(post, kind: str) -> dict:
    return {
        "type": kind,
        "post_id": str(post.id),
        "area_level": post.target_level,
        "area_id": post.target_area_id,
        "urgent": "1" if post.is_urgent else "0",
    }


def queue_pushes(messages: list[list[str]], body: str, data: dict) -> None:
    """One push job for many officials: messages is [[user_id, title], ...]."""
    if messages:
        async_task("apps.notifications.tasks.send_push_to_users", messages, body, data, group="push")


def notify_users(users, *, post, kind: str, template_key: str, **extra) -> list[Notification]:
    """Inbox item and a push for each user, in their own language.

    This runs in the request that changed the post, so its cost must not grow with the number of
    reviewers: the text is rendered once per language, the inbox items are one INSERT, and the
    pushes are one job.
    """
    users = list(users)
    if not users:
        return []
    texts = {
        language: render(template_key, language, **_values(post, language, **extra))[:255]
        for language in {user.preferred_language for user in users}
    }
    created = Notification.objects.bulk_create([
        Notification(
            user=user,
            kind=kind,
            title=texts[user.preferred_language],
            body=post.title[:500],
            post=post,
            area_level=post.target_level,
            area_id=post.target_area_id,
        )
        for user in users
    ])
    queue_pushes(
        [[str(user.pk), texts[user.preferred_language]] for user in users], post.title, _push_data(post, kind),
    )
    return created


def announce_to_citizens(post) -> None:
    """Queue one job that pushes to the topic of each of the post's areas, in the post's language.

    A phone hears it once: its app follows its village's, mandal's, district's and state's topics,
    and a post never has two areas where one contains the other. Every post goes out at high
    priority while PUSH_ALL_POSTS_HIGH_PRIORITY is on (the default since 2026-11-04); with it off,
    only urgent posts do. Urgent posts show on the app's "urgent" channel either way.
    """
    high = post.is_urgent or settings.PUSH_ALL_POSTS_HIGH_PRIORITY
    title = render("post_published", post.language, **_values(post, post.language))
    async_task(
        "apps.notifications.tasks.send_push_to_topics",
        [topic_for(ref.level, ref.id) for ref in post.target_refs],
        title[:255],
        post.title,
        _push_data(post, NotificationKind.POST_PUBLISHED),
        "high" if high else "normal",
        group="push",
    )


def latest_comment(post) -> str:
    action = post.review_actions.order_by("-created_at").first()
    return action.comment if action else ""


AUTHOR_MESSAGES = {
    "PUBLISHED": (NotificationKind.POST_PUBLISHED, "post_approved"),
    "RECHECK": (NotificationKind.POST_RECHECK, "post_recheck"),
    "DISCARDED": (NotificationKind.POST_DISCARDED, "post_discarded"),
    "UNPUBLISHED": (NotificationKind.POST_UNPUBLISHED, "post_unpublished"),
    # Only citizen posts are BLOCKED; the phone hears "discarded", as before 2026-11-20.
    "BLOCKED": (NotificationKind.POST_DISCARDED, "post_discarded"),
}


def tell_author(post, actor=None) -> list[Notification]:
    """After a reviewer's decision: tell the author what happened to their post."""
    if actor is not None and actor.pk == post.author_id:
        return []
    message = AUTHOR_MESSAGES.get(post.status)
    if message is None:
        return []
    kind, template_key = message
    author = User.objects.filter(pk=post.author_id, is_active=True)
    return notify_users(author, post=post, kind=kind, template_key=template_key, comment=latest_comment(post))


def tell_citizen(post) -> bool:
    """After a decision on a citizen post: push the result to the phone that wrote it (contract section 15, CP4).

    Same texts as tell_author, in the phone's language. No inbox item: citizens have no account.
    Returns whether a push was queued (the phone sent an FCM token and the status is one to report).
    """
    if not post.citizen_id:
        return False
    message = AUTHOR_MESSAGES.get(post.status)
    device = post.citizen
    if message is None or not device.fcm_token:
        return False
    kind, template_key = message
    text = render(template_key, device.language, **_values(post, device.language, comment=latest_comment(post)))
    async_task(
        "apps.notifications.tasks.send_push_to_citizen",
        str(device.pk),
        text[:255],
        post.title,
        _push_data(post, kind),
        group="push",
    )
    return True


MANAGE_SUPER_ADMINS = "accounts.manage_super_admin"


def tell_super_admins(actor, user) -> list[Notification]:
    """A Super Admin made `user` a Super Admin: every OTHER active Super Admin gets an inbox item and a push.

    Neither the giver nor the new holder is told. The text names both people, never a phone or email.
    """
    others = (
        authz.holders(MANAGE_SUPER_ADMINS, platform_wide=True)
        .exclude(pk__in=[actor.pk, user.pk])
        .distinct()
    )
    others = list(others)

    def text(language):
        actor_name = (actor.name_te if language == "te" and actor.name_te else actor.name) or actor.username
        user_name = (user.name_te if language == "te" and user.name_te else user.name) or user.username
        return render("super_admin_added", language, actor=actor_name, name=user_name)[:255]

    texts = {language: text(language) for language in {other.preferred_language for other in others}}
    created = Notification.objects.bulk_create([
        Notification(user=other, kind=NotificationKind.ACCOUNT, title=texts[other.preferred_language])
        for other in others
    ])
    queue_pushes(
        [[str(other.pk), texts[other.preferred_language]] for other in others],
        "",
        {"type": NotificationKind.ACCOUNT, "user_id": str(user.pk)},
    )
    return created


SERVICE_MANAGE = "service_requests.manage_service_requests"


SERVICE_REQUEST_PUSHES_TASK = "apps.notifications.tasks.send_service_request_pushes"


def service_request_push(request, template_key: str, language: str) -> tuple[str, str, dict]:
    """(title, body, data) of a push about a service request, in `language`.

    The title names the service, the area and the citizen's name; never the phone, email or address.
    The body is the service's name. Used for the inbox item here and by the push job, which writes the
    text when it sends, so the citizen's name never sits in the job tables (BVTGC-78).
    """
    area = AreaDescriber(language).describe(AreaRef(AreaLevel.VILLAGE, request.village_id))
    service = request.service.display_name(language)
    title = render(template_key, language, area=area["name"] if area else "", service=service, name=request.name)[:255]
    data = {
        "type": _request_kind(request),
        "request_id": str(request.pk),
        "area_level": AreaLevel.VILLAGE,
        "area_id": request.village_id,
    }
    return title, service, data


def _request_kind(request) -> str:
    """The inbox kind and push type of a request: PRODUCT_REQUEST for a product's (BVTGC-248), which the app opens on
    its Products page, else SERVICE_REQUEST."""
    return NotificationKind.PRODUCT_REQUEST if request.kind == "PRODUCT" else NotificationKind.SERVICE_REQUEST


def _service_request_notes(recipients: list, request) -> list[Notification]:
    """Inbox items and pushes about a service request; recipients is [(user, template_key), ...].

    Each text is in the user's language. One text per template and language, one INSERT, and one push
    job for all recipients. The job gets only ids and template keys, not the texts: it writes them
    itself (service_request_push), so the citizen's name is not stored with the job or its retries.
    """
    if not recipients:
        return []
    texts = {}  # (template_key, language) -> (title, body, data)
    for user, template_key in recipients:
        key = (template_key, user.preferred_language)
        if key not in texts:
            texts[key] = service_request_push(request, template_key, user.preferred_language)
    created = Notification.objects.bulk_create([
        Notification(
            user=user,
            kind=_request_kind(request),
            title=texts[template_key, user.preferred_language][0],
            body=texts[template_key, user.preferred_language][1][:500],
            service_request=request,
            area_level=AreaLevel.VILLAGE,
            area_id=request.village_id,
        )
        for user, template_key in recipients
    ])
    async_task(
        SERVICE_REQUEST_PUSHES_TASK,
        request.pk,
        [[str(user.pk), template_key] for user, template_key in recipients],
        group="push",
    )
    return created


def notify_service_request(request) -> list[Notification]:
    """A citizen's new request: the admins of its village, mandal and district each get an inbox item and a push.

    The admin it was assigned to gets "assigned to you". Like posts, the Super Admin is not pinged
    for every request; they see the list in the console. A product request (BVTGC-248) is for the Distributor only:
    the admins of the area do not see product requests, so only the assignee is told.
    """
    if request.kind == "PRODUCT":
        return [note for note in [tell_assignee(request)] if note is not None]
    village = AreaRef(AreaLevel.VILLAGE, request.village_id)
    areas = [AreaRef(level, area_id) for level, area_id in ancestry(village).items()]
    users = authz.holders(SERVICE_MANAGE, areas, platform_wide=False).distinct() if areas else User.objects.none()
    return _service_request_notes(
        [
            (user, "service_request_assigned_you" if user.pk == request.assigned_to_id else "service_request_new")
            for user in users
        ],
        request,
    )


def tell_assignee(request) -> Notification | None:
    """After an official re-assigns a request: tell the new assignee."""
    assignee = User.objects.filter(pk=request.assigned_to_id, is_active=True).first()
    if assignee is None:
        return None
    return _service_request_notes([(assignee, "service_request_assigned_you")], request)[0]


def tell_assignee_cancelled(request) -> Notification | None:
    """After the citizen cancels a request: tell the official holding it. Nobody when it was unassigned."""
    assignee = User.objects.filter(pk=request.assigned_to_id, is_active=True).first()
    if assignee is None:
        return None
    return _service_request_notes([(assignee, "service_request_cancelled")], request)[0]


def service_request_update_push(request, status: str, language: str) -> tuple[str, str, dict]:
    """(title, body, data) of the push that tells the citizen their request moved to `status`.

    Written by the push job when it sends, so the official's note (free text that may name people)
    never sits in the job tables or a retry's arguments (finding BE-JOB-201, as BVTGC-78 did for officials).
    """
    from apps.service_requests.models import status_label

    label = status_label(status, language)
    title = render(
        "service_request_updated", language,
        service=request.service.display_name(language), status=label, note=request.note,
    )
    data = {"type": "SERVICE_REQUEST_UPDATED", "request_id": str(request.pk), "status": status}
    return title[:255], (request.note or label)[:500], data


SERVICE_REQUEST_UPDATE_TASK = "apps.notifications.tasks.send_service_request_update"


def tell_citizen_service_request(request) -> bool:
    """After a status change: push the new status (and the note) to the phone that sent the request.
    The job gets the request's id and the new status only."""
    if not request.device.fcm_token:
        return False
    async_task(SERVICE_REQUEST_UPDATE_TASK, request.pk, request.status, group="push")
    return True


def escalation_levels(refs: list[AreaRef], level: str) -> dict[AreaRef, str]:
    """Which level to alert for each of a post's areas when the post climbs to `level`.

    The post climbs from its lowest area. An area whose ladder has `level` above it is alerted
    there. One already above `level` (a district while the post's villages reach the mandals) is
    alerted once, at its own next level up, on the first escalation only.
    """
    lowest = max((ref.level for ref in refs), key=lambda lv: DEPTH[lv])
    if lowest == AreaLevel.STATE:
        # A post for Everyone, escalated once at the state (2026-12-30): its reviewers, the Super Admins.
        return {ref: AreaLevel.STATE for ref in refs}
    first = level == NEXT_LEVEL_UP.get(lowest)
    alerts = {}
    for ref in refs:
        if DEPTH[ref.level] > DEPTH[level]:
            alerts[ref] = level
        elif first and NEXT_LEVEL_UP.get(ref.level):
            alerts[ref] = NEXT_LEVEL_UP[ref.level]
    return alerts


def alert_escalation(post, level: str, hours: int) -> list[Notification]:
    alerts = escalation_levels(post.target_refs, level)
    below_state = {ref: {lv} for ref, lv in alerts.items() if lv != AreaLevel.STATE}
    users = admins_over_targets(below_state, include_super_admins=AreaLevel.STATE in alerts.values())
    return notify_users(
        users.exclude(pk=post.author_id),
        post=post,
        kind=NotificationKind.ESCALATION,
        template_key="escalation",
        hours=hours,
    )


# --- The citizen wallet (BVTGC-129) ----------------------------------------------------------------------------

WALLET_EVENTS = (
    "referral_joined", "points_confirmed", "points_not_confirmed", "stay_bonus", "post_points", "post_points_taken",
)


def tell_wallets(event: str, referral_id, recipients: list[tuple]) -> int:
    """A push to citizens' wallet accounts, each in their own language: `recipients` is [(user, values)].

    Push only, with no inbox item: the wallet history is the record (contract section 21). The phones are
    the ones the app registered with POST /devices/ and the citizen's login; a blocked or deleted account
    has none. Data holds ids only. Returns how many accounts were queued.
    """
    messages = [
        [str(user.pk), render(event, user.preferred_language or "te", **values)[:255]]
        for user, values in recipients
        if user.is_active
    ]
    queue_pushes(messages, "", {"type": NotificationKind.WALLET, "event": event,
                            "referral_id": "" if referral_id is None else str(referral_id)})
    return len(messages)
