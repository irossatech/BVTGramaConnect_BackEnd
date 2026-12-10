"""Officials' wallet (lead's decision of 2026-12-10): the email's canonical form, its confirmation, the referral
code and the phone's hashed Android ID on the official's user. Schema only; 0015 fills email_key and 0016
makes it unique (schema and data steps apart, .claude/conventions.md)."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0013_citizen_wallet_permissions")]

    operations = [
        migrations.AddField(
            model_name="user",
            name="email_key",
            field=models.CharField(blank=True, editable=False, max_length=254, null=True),
        ),
        migrations.AddField(
            model_name="user",
            name="email_verified_at",
            field=models.DateTimeField(blank=True, editable=False, null=True, verbose_name="email confirmed"),
        ),
        migrations.AddField(
            model_name="user",
            name="referral_code",
            field=models.CharField(blank=True, editable=False, max_length=8, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="user",
            name="wallet_android_id_hash",
            field=models.CharField(blank=True, editable=False, max_length=64),
        ),
    ]
