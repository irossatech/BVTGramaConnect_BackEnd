"""Existing citizen accounts get their village's Distributor (owner's decision of 2026-12-17, BVTGC-236).

Data only (the field is 0010): for each village with an active Distributor, its accounts without one get the
Distributor with the oldest assignment, as apps/citizens/distributors.py does from now on. One UPDATE per village
that has a Distributor. The reverse clears the link (no data is lost: it is worked out again by village).
"""

from django.db import migrations


def forwards(apps, schema_editor):
    CitizenAccount = apps.get_model("citizens", "CitizenAccount")
    RoleAssignment = apps.get_model("accounts", "RoleAssignment")
    rows = (
        RoleAssignment.objects.filter(
            is_active=True, user__is_active=True, area_level="VILLAGE",
            group__permissions__content_type__app_label="bills", group__permissions__codename="make_recharge",
        )
        .order_by("area_id", "assigned_at", "pk")
        .values_list("area_id", "user_id")
    )
    first = {}
    for village_id, user_id in rows.iterator(chunk_size=2000):
        first.setdefault(village_id, user_id)
    for village_id, user_id in first.items():
        CitizenAccount.objects.filter(
            village_id=village_id, distributor__isnull=True, deleted_at__isnull=True
        ).update(distributor_id=user_id)


def backwards(apps, schema_editor):
    apps.get_model("citizens", "CitizenAccount").objects.exclude(distributor=None).update(distributor=None)


class Migration(migrations.Migration):
    dependencies = [
        ("citizens", "0010_citizenaccount_distributor"),
        ("accounts", "0018_distributor_permissions"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
