# BVTGC-217: lifetime active days for the stay-active bonus. Every account starts at 0 (no backfill).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('citizens', '0008_official_code_new_mobile'),
    ]

    operations = [
        migrations.AddField(
            model_name='citizenaccount',
            name='active_days_total',
            field=models.PositiveIntegerField(default=0),
        ),
    ]
