import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('campaigns', '0022_campaignlead_sending_claim'),
    ]

    operations = [
        migrations.CreateModel(
            name='CampaignDailySendCount',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('date', models.DateField()),
                ('count', models.PositiveIntegerField(default=0)),
                ('campaign', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='campaigns.campaign')),
            ],
            options={
                'constraints': [
                    models.UniqueConstraint(
                        fields=('campaign', 'date'),
                        name='unique_daily_send_count_per_campaign',
                    ),
                ],
            },
        ),
    ]
