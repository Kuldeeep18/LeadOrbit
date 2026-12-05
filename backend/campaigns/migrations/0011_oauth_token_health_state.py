from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("campaigns", "0010_custom_mailbox_security_updates"),
    ]

    operations = [
        migrations.AddField(
            model_name="connectedemailaccount",
            name="oauth_health_status",
            field=models.CharField(default="UNKNOWN", max_length=20),
        ),
        migrations.AddField(
            model_name="connectedemailaccount",
            name="oauth_health_notified_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
