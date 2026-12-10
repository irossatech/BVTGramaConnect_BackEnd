"""One email per official (official wallet, OFR-2): email_key becomes unique, after 0015 filled it."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0015_fill_official_email_keys")]

    operations = [
        migrations.AlterField(
            model_name="user",
            name="email_key",
            field=models.CharField(blank=True, editable=False, max_length=254, null=True, unique=True),
        ),
    ]
