"""
Django signals to automatically maintain cached counters on Campaign model.
This ensures real-time consistency when CampaignLead records are modified.
"""

from django.db.models.signals import post_save, post_delete, pre_delete, pre_save
from django.dispatch import receiver
from .models import CampaignLead, Campaign, ConnectedEmailAccount


@receiver(pre_delete, sender=ConnectedEmailAccount)
def mark_disconnected_sender(sender, instance, using, **kwargs):
    Campaign._base_manager.using(using).filter(connected_account_id=instance.pk).update(
        sender_disconnected=True,
    )


def _update_campaign_counters(campaign):
    """
    Recalculate and update all cached counters for a campaign in a single aggregate query.
    Called when a CampaignLead changes.
    """
    from django.db.models import Count, Q

    stats = CampaignLead.objects.filter(campaign=campaign).aggregate(
        leads_count=Count('id'),
        sent_count=Count('id', filter=Q(status__in=['ACTIVE', 'FINISHED', 'REPLIED', 'BOUNCED'])),
        open_count=Count('id', filter=Q(last_opened_at__isnull=False)),
        reply_count=Count('id', filter=Q(status='REPLIED')),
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
        campaign = Campaign.objects.get(id=instance.campaign_id)
        _update_campaign_counters(campaign)
    except Campaign.DoesNotExist:
        # Campaign was already deleted, nothing to update
        pass
