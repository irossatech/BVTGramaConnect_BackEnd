"""The Distributor's referral reward becomes plain points (owner's decision of 2026-12-30): its starting value on
each server is today's reward, the official multiplier x the citizen reward, at most 100.

Without a saved multiplier or citizen reward the Django setting DISTRIBUTOR_REFERRAL_POINTS already works this out
from the other two, so no row is written. When the Super Admin has saved either of them in the console, the row
DISTRIBUTOR_REFERRAL_POINTS is written from the saved values. Reverse: the row is removed again."""

from django.conf import settings
from django.db import migrations

KEY = "DISTRIBUTOR_REFERRAL_POINTS"


def starting_value(apps, schema_editor):
    SettingOverride = apps.get_model("posts", "SettingOverride")
    saved = dict(
        SettingOverride.objects.filter(key__in=["OFFICIAL_REFERRAL_MULTIPLIER", "REFERRAL_REWARD_POINTS"])
        .values_list("key", "value")
    )
    if not saved or SettingOverride.objects.filter(key=KEY).exists():
        return
    multiplier = int(saved.get("OFFICIAL_REFERRAL_MULTIPLIER", settings.OFFICIAL_REFERRAL_MULTIPLIER))
    reward = int(saved.get("REFERRAL_REWARD_POINTS", settings.REFERRAL_REWARD_POINTS))
    SettingOverride.objects.create(key=KEY, value=max(1, min(multiplier * reward, 100)))


def remove(apps, schema_editor):
    apps.get_model("posts", "SettingOverride").objects.filter(key=KEY).delete()


class Migration(migrations.Migration):
    dependencies = [("posts", "0019_post_category_optional")]

    operations = [migrations.RunPython(starting_value, remove)]
