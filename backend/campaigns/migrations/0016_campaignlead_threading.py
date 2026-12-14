from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('campaigns', '0015_mailbox_warmup')]

    operations = [
        migrations.AddField(
            model_name='campaignlead',
            name='sent_message_ids',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='campaignlead',
            name='gmail_thread_id',
            field=models.CharField(blank=True, default='', max_length=255),
        ),
        migrations.AddField(
            model_name='campaignlead',
            name='gmail_references',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name='campaignlead',
            name='gmail_thread_subject',
            field=models.TextField(blank=True, default=''),
        ),
    ]
