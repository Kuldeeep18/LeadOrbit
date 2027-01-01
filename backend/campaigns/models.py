from django.db import models
from django.conf import settings
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
from tenants.models import TenantModel
from leads.models import Lead
import uuid

from .fields import EncryptedTextField

MAILBOX_WARMUP_LIMITS = (10, 15, 25, 40, 60, 85, 120, 170, 240, 330, 450, 600, 800)


class ConnectedEmailAccount(TenantModel):
    PROVIDER_CHOICES = (
        ('GOOGLE', 'Google'),
        ('MICROSOFT', 'Microsoft'),
        ('CUSTOM', 'Custom SMTP/IMAP'),
    )
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email_address = models.EmailField()
    provider = models.CharField(max_length=20, choices=PROVIDER_CHOICES, default='GOOGLE')
    connected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='connected_email_accounts',
    )
    access_token = EncryptedTextField(blank=True, default='')
    refresh_token = EncryptedTextField(blank=True, null=True)
    token_expiry = models.DateTimeField(null=True, blank=True)
    oauth_health_status = models.CharField(max_length=20, default='UNKNOWN')
    oauth_health_notified_at = models.DateTimeField(null=True, blank=True)
    smtp_host = models.CharField(max_length=255, blank=True, null=True)
    smtp_port = models.PositiveIntegerField(blank=True, null=True)
    smtp_username = models.CharField(max_length=255, blank=True, null=True)
    smtp_password = EncryptedTextField(blank=True, null=True)
    smtp_use_tls = models.BooleanField(default=True)
    smtp_use_ssl = models.BooleanField(default=False)
    imap_host = models.CharField(max_length=255, blank=True, null=True)
    imap_port = models.PositiveIntegerField(blank=True, null=True)
    imap_username = models.CharField(max_length=255, blank=True, null=True)
    imap_password = EncryptedTextField(blank=True, null=True)
    imap_use_ssl = models.BooleanField(default=True)
    warmup_enabled = models.BooleanField(default=False)
    warmup_start_date = models.DateField(null=True, blank=True)
    warmup_day = models.PositiveSmallIntegerField(default=0)
    daily_send_limit = models.PositiveIntegerField(null=True, blank=True)

    @staticmethod
    def initial_warmup_fields(ceiling):
        limit = min(MAILBOX_WARMUP_LIMITS[0], ceiling)
        return {
            'warmup_enabled': limit < ceiling,
            'warmup_start_date': timezone.now().date(),
            'warmup_day': 1,
            'daily_send_limit': limit,
        }

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Lower('email_address'),
                'organization',
                'connected_by',
                'provider',
                condition=Q(provider='CUSTOM'),
                name='uniq_custom_connected_account_per_user_email',
            ),
        ]

    def __str__(self):
        return f"{self.email_address} ({self.get_provider_display()})"

class Campaign(TenantModel):
    STATUS_CHOICES = (
        ('DRAFT', 'Draft'),
        ('ACTIVE', 'Active'),
        ('PAUSED', 'Paused'),
        ('COMPLETED', 'Completed')
    )
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='DRAFT')
    settings = models.JSONField(default=dict, blank=True)
    connected_account = models.ForeignKey(ConnectedEmailAccount, on_delete=models.SET_NULL, null=True, blank=True, related_name='campaigns')
    # SET_NULL alone cannot distinguish a disconnected sender from an optional one.
    sender_disconnected = models.BooleanField(default=False, editable=False)
    last_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When an email step was last dispatched for this campaign",
    )
    
    # Cached counters for performance optimization
    leads_count = models.IntegerField(default=0, help_text="Total enrolled leads")
    sent_count = models.IntegerField(default=0, help_text="Leads with sent messages")
    open_count = models.IntegerField(default=0, help_text="Leads that opened emails")
    reply_count = models.IntegerField(default=0, help_text="Leads that replied")
    clicked_count = models.IntegerField(default=0, help_text="Leads that clicked links")
    bounced_count = models.IntegerField(default=0, help_text="Bounced leads")

    def __str__(self):
        return self.name

class SequenceStep(TenantModel):
    CHANNEL_CHOICES = (
        ('EMAIL', 'Email'),
        ('SMS', 'SMS'),
        ('CALL', 'Phone Call'),
        ('WHATSAPP', 'WhatsApp'),
        ('LINKEDIN', 'LinkedIn'),
        ('WAIT', 'Wait'),
        ('MANUAL', 'Manual Task'),
        ('CONDITION_OPEN', 'Condition: Opened Email'),
        ('CONDITION_REPLY', 'Condition: Replied'),
        ('CONDITION_CLICK', 'Condition: Clicked Link'),
    )
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name='steps')
    step_order = models.IntegerField()
    channel_type = models.CharField(max_length=20, choices=CHANNEL_CHOICES)
    delay_minutes = models.IntegerField(default=0)
    template_subject = models.TextField(blank=True, null=True)
    template_body = models.TextField(blank=True, null=True)

    class Meta:
        ordering = ['step_order']

    def __str__(self):
        return f"{self.campaign.name} - Step {self.step_order} ({self.channel_type})"

class EmailTemplate(TenantModel):
    name = models.CharField(max_length=255)
    subject = models.TextField()
    body = models.TextField()
    category = models.CharField(max_length=50, blank=True, default='general')
    usage_count = models.IntegerField(default=0)

    def __str__(self):
        return self.name

class CampaignLead(TenantModel):
    STATUS_CHOICES = (
        ('ENROLLED', 'Enrolled'),
        ('ACTIVE', 'Active'),
        ('PAUSED', 'Paused'),
        ('REPLIED', 'Replied'),
        ('BOUNCED', 'Bounced'),
        ('SKIPPED', 'Skipped'),
        ('FINISHED', 'Finished')
    )
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name='enrolled_leads')
    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name='campaigns')
    current_step = models.ForeignKey(SequenceStep, on_delete=models.SET_NULL, null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='ENROLLED')
    next_execution_time = models.DateTimeField(null=True, blank=True)
    sending_claimed_at = models.DateTimeField(null=True, blank=True)
    sending_claim_token = models.CharField(max_length=64, null=True, blank=True)
    last_sent_message_id = models.CharField(max_length=255, null=True, blank=True)
    sent_message_ids = models.JSONField(default=list, blank=True)
    processed_reply_ids = models.JSONField(default=list, blank=True)
    reply_processing_claim = models.JSONField(default=dict, blank=True)
    pending_reply_queue = models.JSONField(default=list, blank=True)
    gmail_thread_id = models.CharField(max_length=255, blank=True, default='')
    gmail_references = models.JSONField(default=list, blank=True)
    gmail_thread_subject = models.TextField(blank=True, default='')
    last_opened_at = models.DateTimeField(null=True, blank=True)
    last_clicked_at = models.DateTimeField(null=True, blank=True)
    last_replied_at = models.DateTimeField(null=True, blank=True)
    # Set only for non-OOO (human) replies, so reply counts survive OOO resume.
    last_human_reply_at = models.DateTimeField(null=True, blank=True)
    ooo_resume_at = models.DateTimeField(null=True, blank=True)
    bounce_type = models.CharField(max_length=32, null=True, blank=True)
    bounce_code = models.CharField(max_length=64, null=True, blank=True)
    bounce_reason = models.TextField(null=True, blank=True)
    REPLY_CLASSIFICATION_CHOICES = (
        ('INTERESTED', 'Interested'),
        ('NOT_INTERESTED', 'Not Interested'),
        ('UNSUBSCRIBE', 'Unsubscribe'),
        ('MEETING_BOOKED', 'Meeting Booked'),
        ('OTHER', 'Other'),
    )
    reply_classification = models.CharField(
        max_length=20,
        choices=REPLY_CLASSIFICATION_CHOICES,
        null=True,
        blank=True,
    )

    class Meta:
        unique_together = ('campaign', 'lead')
        indexes = [
            models.Index(fields=['status', 'next_execution_time']),
        ]

    def message_ids(self):
        """Include pre-migration sends until the next successful send saves them."""
        ids = list(self.sent_message_ids)
        if self.last_sent_message_id and self.last_sent_message_id not in ids:
            ids.append(self.last_sent_message_id)
        return ids

    def __str__(self):
        return f"{self.lead.email} in {self.campaign.name}"

class DailySendCount(TenantModel):
    """How many emails an organization has sent on one day, all campaigns combined."""
    date = models.DateField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['organization', 'date'],
                name='unique_daily_send_count_per_organization',
            ),
        ]

    def __str__(self):
        return f"{self.organization_id} {self.date}: {self.count}"


class MailboxDailySendCount(models.Model):
    mailbox = models.ForeignKey(ConnectedEmailAccount, on_delete=models.CASCADE)
    date = models.DateField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['mailbox', 'date'],
                name='unique_daily_send_count_per_mailbox',
            ),
        ]


class CampaignDailySendCount(models.Model):
    """How many emails a single campaign has sent on one day."""
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE)
    date = models.DateField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['campaign', 'date'],
                name='unique_daily_send_count_per_campaign',
            ),
        ]

    def __str__(self):
        return f"{self.campaign_id} {self.date}: {self.count}"
