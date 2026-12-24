from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('campaigns', '0018_campaignlead_processed_reply_ids')]
    operations = [
        migrations.AddField(
            model_name='campaignlead',
            name='reply_processing_claim',
            field=models.JSONField(default=dict, blank=True),
        ),
        migrations.AlterField(
            model_name='campaignlead',
            name='reply_classification',
            field=models.CharField(
                max_length=20, null=True, blank=True,
                choices=[('INTERESTED', 'Interested'), ('NOT_INTERESTED', 'Not Interested'),
                         ('UNSUBSCRIBE', 'Unsubscribe'), ('MEETING_BOOKED', 'Meeting Booked'),
                         ('OTHER', 'Other')],
            ),
        ),
    ]
