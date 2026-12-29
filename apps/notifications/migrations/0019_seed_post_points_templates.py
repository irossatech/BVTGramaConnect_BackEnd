from django.db import migrations

# Frozen copy of the defaults at the time of this migration (BVTGC-254: the pushes for points given and taken
# back for a post, contract section 21). Later edits to notifications/templates_data.py do not change databases
# already seeded.
TEMPLATES = [
    ("post_points", "పోస్ట్ పాయింట్లు", "Points for a post", "push", "wallet",
     'మీ పోస్ట్ "{title}" కోసం {points} పాయింట్లు మీ వాలెట్‌లో చేరాయి.',
     '{points} points are in your wallet for your post "{title}".', ["points", "title"], True, 34),
    ("post_points_taken", "పోస్ట్ పాయింట్లు వెనక్కి", "Points for a post taken back", "push", "wallet",
     'మీ పోస్ట్ "{title}" ఇప్పుడు కనిపించడం లేదు, కాబట్టి {points} పాయింట్లు వెనక్కి తీసుకోబడ్డాయి.',
     '{points} points were taken back: your post "{title}" is no longer shown.', ["points", "title"], True, 35),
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
    dependencies = [("notifications", "0018_seed_stay_bonus_template")]

    operations = [migrations.RunPython(seed, unseed)]
