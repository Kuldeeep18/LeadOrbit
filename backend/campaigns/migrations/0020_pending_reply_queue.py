from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('campaigns', '0019_reply_processing_claim')]
    operations = [
        migrations.AddField(
            model_name='campaignlead',
            name='pending_reply_queue',
            field=models.JSONField(default=list, blank=True),
        ),
    ]
