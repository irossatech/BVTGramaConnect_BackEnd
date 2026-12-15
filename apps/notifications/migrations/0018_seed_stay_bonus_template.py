from django.db import migrations

# Frozen copy of the default at the time of this migration (BVTGC-217: the stay-active bonus push, contract
# section 21). Later edits to notifications/templates_data.py do not change databases already seeded.
TEMPLATES = [
    ("stay_bonus", "యాక్టివ్ బోనస్", "Stay-active bonus", "push", "wallet",
     "యాప్‌ను వాడుతూ ఉన్నందుకు {points} బోనస్ పాయింట్లు మీ వాలెట్‌లో చేరాయి.",
     "{points} bonus points are in your wallet for staying active on the app.", ["points", "steps"], True, 33),
]


def seed(apps, schema_editor):
    NotificationTemplate = apps.get_model("notifications", "NotificationTemplate")
    for key, name_te, name_en, channel, recipient, text_te, text_en, variables, editable, order in TEMPLATES:
        NotificationTemplate.objects.get_or_create(
            key=key,
            defaults={
                "name_te": name_te,
                "name_en": name_en,
                "channel": channel,
                "recipient": recipient,
                "text_te": text_te,
                "text_en": text_en,
                "variables": variables,
                "editable": editable,
                "order": order,
            },
        )


def unseed(apps, schema_editor):
    apps.get_model("notifications", "NotificationTemplate").objects.filter(key__in=[row[0] for row in TEMPLATES]).delete()


class Migration(migrations.Migration):
    dependencies = [("notifications", "0017_notification_prune_index")]

    operations = [migrations.RunPython(seed, unseed)]
