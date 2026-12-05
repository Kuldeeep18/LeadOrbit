from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("campaigns", "0013_merge_oauth_token_health_dailysendcount"),
    ]

    operations = [
        migrations.AddField(
            model_name="campaignlead",
            name="ooo_resume_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
