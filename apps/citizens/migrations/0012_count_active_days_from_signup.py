"""Existing citizen accounts count their stay-active days from their own sign-up day (BVTGC-217).

Data only (the field is 0009, which started every count at 0): each account's active_days_total becomes the number
of its CitizenActiveDay rows, one per India date the app was used with it since sign-up (the sign-up day, logins,
password resets, app opens). Housekeeping deletes rows older than 60 days, so this is exact for every account opened
in the last 60 days, which is every production account at the time of writing (wallet live from 2026-12-02). A count
is never lowered. Nothing is paid here: due steps are paid on the citizen's next app open (record_active_day).

Irreversible in effect: the reverse leaves the counts as they are, since the earlier values are not kept.
"""

from django.db import migrations
from django.db.models import Count

BATCH = 1000


def forwards(apps, schema_editor):
    CitizenAccount = apps.get_model("citizens", "CitizenAccount")
    CitizenActiveDay = apps.get_model("citizens", "CitizenActiveDay")
    days = dict(
        CitizenActiveDay.objects.filter(account__deleted_at__isnull=True)
        .values("account_id").annotate(n=Count("id")).order_by().values_list("account_id", "n")
    )
    changed = []
    accounts = CitizenAccount.objects.filter(deleted_at__isnull=True).only("pk", "active_days_total")
    for account in accounts.iterator(chunk_size=BATCH):
        n = days.get(account.pk, 0)
        if n > account.active_days_total:
            account.active_days_total = n
            changed.append(account)
        if len(changed) >= BATCH:
            CitizenAccount.objects.bulk_update(changed, ["active_days_total"])
            changed = []
    if changed:
        CitizenAccount.objects.bulk_update(changed, ["active_days_total"])


class Migration(migrations.Migration):
    dependencies = [
        ("citizens", "0011_give_citizens_their_distributor"),
    ]

    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
