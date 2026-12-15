# BVTGC-220: ad views. Ad.views starts at 0 for every ad; AdView holds one row per install that saw an ad.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('ads', '0002_ad_video'),
        ('citizens', '0009_citizenaccount_active_days_total'),
    ]

    operations = [
        migrations.AddField(
            model_name='ad',
            name='views',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.CreateModel(
            name='AdView',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('ad', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='seen_by', to='ads.ad')),
                ('device', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to='citizens.citizendevice')),
            ],
            options={
                'constraints': [models.UniqueConstraint(fields=('ad', 'device'), name='ad_view_once_per_device')],
            },
        ),
    ]
