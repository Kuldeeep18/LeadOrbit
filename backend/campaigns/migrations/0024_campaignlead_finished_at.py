from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('campaigns', '0023_campaigndailysendcount'),
    ]

    operations = [
        migrations.AddField(
            model_name='campaignlead',
            name='finished_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
