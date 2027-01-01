from django.db import migrations, models
from django.db.models import F, Q


def backfill_last_human_reply_at(apps, schema_editor):
    """
    Backfill rule for existing rows.

    last_replied_at alone cannot tell a resumed OUT_OF_OFFICE reply apart from
    an unclassified human reply, so only copy it where there is durable
    evidence of a human reply:
    - status='REPLIED' (the lead was stopped by a reply), or
    - reply_classification is set (only non-OOO replies store one).
    Rows that only have last_replied_at (for example a resumed OOO lead, or a
    reply recorded without classification) are left empty so OOO replies are
    not counted. status='REPLIED' rows still count through the status check.
    """
    CampaignLead = apps.get_model('campaigns', 'CampaignLead')
    CampaignLead.objects.filter(last_replied_at__isnull=False).filter(
        Q(status='REPLIED') | Q(reply_classification__isnull=False)
    ).update(last_human_reply_at=F('last_replied_at'))


class Migration(migrations.Migration):

    dependencies = [
        ('campaigns', '0023_campaigndailysendcount'),
    ]

    operations = [
        migrations.AddField(
            model_name='campaignlead',
            name='last_human_reply_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(backfill_last_human_reply_at, migrations.RunPython.noop),
    ]
