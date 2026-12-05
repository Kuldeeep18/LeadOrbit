from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tenants", "0003_organization_global_daily_send_limit"),
    ]

    operations = [
        migrations.AddField(
            model_name="organization",
            name="webhook_url",
            field=models.URLField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="organization",
            name="webhook_secret",
            field=models.CharField(blank=True, default="", max_length=128),
        ),
    ]
