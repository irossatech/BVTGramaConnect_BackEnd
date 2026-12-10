"""Officials' wallets (lead's decision of 2026-12-10): a wallet, and a referral's referrer, belong to the user.

A citizen account's primary key is its user's id, so every stored id is already a user id: no row changes.
Only the foreign keys now point at accounts_user instead of citizens_citizenaccount, and the columns keep
their names (account_id, referrer_id). Wallet.account is renamed holder in Django only: the AlterField sets
db_column first, so the RenameField after it touches nothing in the database. Never written as remove and
add, which would drop the column and every wallet with it.

Schema only. Reversible while no official holds a wallet or has referred anyone.
"""

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("accounts", "0016_official_email_key_unique"),
        ("citizens", "0006_hash_deleted_emails"),
        ("wallet", "0002_wallet_permissions"),
    ]

    operations = [
        migrations.AlterField(
            model_name="wallet",
            name="account",
            field=models.OneToOneField(
                db_column="account_id",
                on_delete=django.db.models.deletion.PROTECT,
                primary_key=True,
                related_name="wallet",
                serialize=False,
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RenameField(model_name="wallet", old_name="account", new_name="holder"),
        migrations.AlterField(
            model_name="referral",
            name="referrer",
            field=models.ForeignKey(
                db_column="referrer_id",
                on_delete=django.db.models.deletion.PROTECT,
                related_name="referrals_made",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="referral",
            name="referrer_is_official",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="referral",
            name="reward_multiplier",
            field=models.PositiveSmallIntegerField(default=1),
        ),
    ]
