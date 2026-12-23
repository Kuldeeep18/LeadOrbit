from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('campaigns', '0017_campaignlead_reply_classification')]
    operations = [
        migrations.AddField(
            model_name='campaignlead',
            name='processed_reply_ids',
            field=models.JSONField(default=list, blank=True),
        ),
    ]
