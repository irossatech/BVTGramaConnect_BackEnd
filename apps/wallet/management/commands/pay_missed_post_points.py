"""Pay officials' posts that earned nothing because the author had no wallet yet (owner's decision of 2026-12-30).
Run once on each server after the release; a dry run unless --apply.

    python manage.py pay_missed_post_points            # dry run: how many posts, officials and points
    python manage.py pay_missed_post_points --apply    # pay them

Only posts still PUBLISHED, by an active official, with no post reward yet, and published on or after the moment
post points (BVTGC-254) went live on this server: the time its migration was applied, or --since. Each post is paid
OFFICIAL_POST_POINTS with the key a live payment uses ("post:<id>:0"), so running it again pays nothing twice.
Each payment is audited and the official is told, as for a new post.
"""

from datetime import datetime, time

from django.core.management.base import BaseCommand, CommandError, no_translations
from django.utils import timezone

from apps.wallet import services


class Command(BaseCommand):
    help = "Pay officials' published posts that missed their post points (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Pay them. Without it, only count.")
        parser.add_argument(
            "--since", metavar="YYYY-MM-DD",
            help="Only posts published on or after this day. Default: when post points went live on this server.",
        )

    @no_translations
    def handle(self, *args, apply=False, since=None, **options):
        if since:
            try:
                day = datetime.strptime(since, "%Y-%m-%d").date()
            except ValueError:
                raise CommandError("--since takes a date like 2026-12-29.") from None
            start = timezone.make_aware(datetime.combine(day, time.min))
        else:
            start = services.post_points_started()
            if start is None:
                raise CommandError("Post points are not on this server yet (wallet migration 0005 not applied).")
        result = services.pay_missed_post_points(start, apply=apply)
        when = timezone.localtime(start).strftime("%Y-%m-%d %H:%M")
        self.stdout.write(
            f"Since {when}: {result['posts']} post(s) by {result['officials']} official(s), "
            f"{result['points']} point(s) in all."
        )
        if apply:
            self.stdout.write(self.style.SUCCESS(f"Paid {result['paid']} post(s)."))
        else:
            self.stdout.write("Dry run: nothing paid. Run again with --apply to pay.")
