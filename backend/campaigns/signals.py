"""
Django signals to automatically maintain cached counters on Campaign model.
This ensures real-time consistency when CampaignLead records are modified.
"""

from django.db.models import Count, Q
from django.db.models.signals import post_save, post_delete, pre_delete, pre_save
from django.dispatch import receiver
from .models import CampaignLead, Campaign, ConnectedEmailAccount


@receiver(pre_delete, sender=ConnectedEmailAccount)
def mark_disconnected_sender(sender, instance, using, **kwargs):
    Campaign._base_manager.using(using).filter(connected_account_id=instance.pk).update(
        sender_disconnected=True,
    )


def human_reply_filter():
    """
    Match CampaignLead rows with a non-OOO human reply.

    Includes leads stopped with status='REPLIED' as well as leads that kept
    progressing (e.g. stop_on_reply=False or CONDITION_REPLY Yes branch) with
    last_human_reply_at recorded. last_human_reply_at is only written for
    non-OOO replies, so OUT_OF_OFFICE replies stay excluded even after the
    lead resumes or its paused step is removed.
    """
    # status='REPLIED' is only trusted for legacy rows without a reply
    # timestamp: a resumed OOO lead can later be marked REPLIED by a
    # CONDITION_REPLY step, and those rows always have last_replied_at set.
    return Q(last_human_reply_at__isnull=False) | Q(status='REPLIED', last_replied_at__isnull=True)


def _update_campaign_counters(campaign):
    """
    Recalculate and update all cached counters for a campaign in a single aggregate query.
    Called when a CampaignLead changes.
    """
    stats = CampaignLead.objects.all_tenants().filter(campaign=campaign, organization_id=campaign.organization_id).aggregate(
        leads_count=Count('id'),
        sent_count=Count('id', filter=Q(status__in=['ACTIVE', 'FINISHED', 'REPLIED', 'BOUNCED'])),
        open_count=Count('id', filter=Q(last_opened_at__isnull=False)),
        reply_count=Count('id', filter=human_reply_filter()),
        clicked_count=Count('id', filter=Q(last_clicked_at__isnull=False)),
        bounced_count=Count('id', filter=Q(status='BOUNCED')),
    )

    campaign.leads_count = stats['leads_count']
    campaign.sent_count = stats['sent_count']
    campaign.open_count = stats['open_count']
    campaign.reply_count = stats['reply_count']
    campaign.clicked_count = stats['clicked_count']
    campaign.bounced_count = stats['bounced_count']
    campaign.save(
        update_fields=[
            'leads_count',
            'sent_count',
            'open_count',
            'reply_count',
            'clicked_count',
            'bounced_count',
        ]
    )


@receiver(post_save, sender=CampaignLead)
def update_campaign_counters_on_save(sender, instance, created, **kwargs):
    """
    When a CampaignLead is created or updated, recalculate campaign counters.
    """
    campaign = instance.campaign
    _update_campaign_counters(campaign)


@receiver(post_delete, sender=CampaignLead)
def update_campaign_counters_on_delete(sender, instance, **kwargs):
    """
    When a CampaignLead is deleted, recalculate campaign counters.
    We need to check if the campaign still exists (it might have been cascade deleted).
    """
    try:
        campaign = Campaign.objects.all_tenants().get(id=instance.campaign_id, organization_id=instance.organization_id)
        _update_campaign_counters(campaign)
    except Campaign.DoesNotExist:
        # Campaign was already deleted, nothing to update
        pass
