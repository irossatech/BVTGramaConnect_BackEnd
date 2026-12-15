# BVTGC-217: the STAY_BONUS entry kind (a choices change only; no column changes).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('wallet', '0003_wallet_holder_is_the_user'),
    ]

    operations = [
        migrations.AlterField(
            model_name='walletentry',
            name='kind',
            field=models.CharField(choices=[('REFERRAL_REWARD', 'Referral Reward'), ('WELCOME_BONUS', 'Welcome Bonus'), ('ADJUSTMENT', 'Adjustment'), ('STAY_BONUS', 'Stay Bonus')], max_length=20),
        ),
    ]
