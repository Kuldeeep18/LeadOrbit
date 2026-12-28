from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('campaigns', '0021_encrypt_secrets')]

    operations = [
        migrations.AddField(
            model_name='campaignlead',
            name='sending_claimed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='campaignlead',
            name='sending_claim_token',
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
    ]
