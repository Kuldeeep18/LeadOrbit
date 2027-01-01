import hmac
from copy import deepcopy
import logging
import time
import urllib.parse
import uuid
from datetime import timedelta
from html import escape

from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, transaction
from django.db.models import BooleanField, Count, ExpressionWrapper, F, Q
from django.http import HttpResponseRedirect, HttpResponseBadRequest
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from users.permissions import IsEmailVerified, IsOrgManager
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from leads.models import Lead
from tenants.throttles import CampaignTestSendThrottle, TenantAIThrottle, TenantRateThrottle
from users.permissions import IsOrgManager

from .models import Campaign, CampaignLead, SequenceStep, EmailTemplate
from .signals import human_reply_filter
from .serializers import CampaignSerializer, SequenceStepSerializer, EmailTemplateSerializer, StepPreviewSerializer
from .email_rendering import is_test_message_id, is_test_subject
from .step_preview import dispatch_test_email, prepare_step_preview

logger = logging.getLogger(__name__)
STALE_AFTER_DAYS = 14


def _secret_matches(expected, provided):
    """Constant-time comparison of a configured shared secret; an empty secret never matches."""
    expected = (expected or '').strip()
    provided = (provided or '').strip()
    return bool(expected) and hmac.compare_digest(expected.encode('utf-8'), provided.encode('utf-8'))


class CampaignViewSet(viewsets.ModelViewSet):
    serializer_class = CampaignSerializer
    queryset = Campaign.objects.all()
    throttle_classes = (TenantRateThrottle,)
    manager_actions = frozenset({
        'create',
        'duplicate',
        'update',
        'partial_update',
        'destroy',
        'enroll',
        'launch',
        'pause',
        'resume',
        'process_now',
        'preview_step',
        'test_send',
    })
    resource_intensive_actions = frozenset({'enroll', 'launch', 'process_now'})

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.action in self.manager_actions:
            permissions.append(IsOrgManager())
        return permissions

    def get_throttles(self):
        throttles = super().get_throttles()
        if self.action in self.resource_intensive_actions:
            throttles.append(TenantAIThrottle())
        if self.action == 'test_send':
            throttles.append(CampaignTestSendThrottle())
        return throttles

    def get_queryset(self):
        if self.action in {'preview_step', 'test_send', 'duplicate'}:
            # These actions do not need to load CampaignLead rows or counters.
            return Campaign.objects.filter(organization_id=self.request.user.organization_id)
        cutoff = timezone.now() - timedelta(days=STALE_AFTER_DAYS)
        return (
            Campaign.objects.filter(organization=self.request.user.organization)
            .select_related('connected_account')
            .prefetch_related('steps', 'enrolled_leads')
            .annotate(
                is_stale=ExpressionWrapper(
                    Q(status='ACTIVE')
                    & (
                        Q(last_sent_at__lt=cutoff)
                        | Q(last_sent_at__isnull=True, created_at__lt=cutoff)
                    ),
                    output_field=BooleanField(),
                )
            )
        )

    def perform_create(self, serializer):
        serializer.save(organization=self.request.user.organization)


    @action(detail=True, methods=['post'])
    def duplicate(self, request, pk=None):
        """Clone configuration and ordered steps, never enrollment or activity history."""
        source = self.get_object()  # Tenant-scoped; get_permissions requires an org manager.
        suffix = ' (Copy)'
        max_length = Campaign._meta.get_field('name').max_length
        name = f'{source.name[:max_length - len(suffix)]}{suffix}'

        with transaction.atomic():
            duplicate = Campaign.objects.create(
                organization=source.organization,
                name=name,
                status='DRAFT',
                settings=deepcopy(source.settings),
                connected_account=source.connected_account,
            )
            source_steps = list(source.steps.all().order_by('step_order', 'id'))
            copied_steps = [
                SequenceStep(
                    organization=source.organization,
                    campaign=duplicate,
                    step_order=step.step_order,
                    channel_type=step.channel_type,
                    delay_minutes=step.delay_minutes,
                    template_subject=step.template_subject,
                    template_body=step.template_body,
                )
                for step in source_steps
            ]
            SequenceStep.objects.bulk_create(copied_steps)

            step_id_map = {
                source_step.pk: copied_step.pk
                for source_step, copied_step in zip(source_steps, copied_steps)
            }
            settings = duplicate.settings
            if isinstance(settings, dict) and isinstance(settings.get('steps'), list):
                settings_changed = False
                for configured_step in settings['steps']:
                    if not isinstance(configured_step, dict) or configured_step.get('id') is None:
                        continue
                    try:
                        source_step_id = uuid.UUID(str(configured_step['id']))
                    except (ValueError, TypeError, AttributeError):
                        continue
                    copied_step_id = step_id_map.get(source_step_id)
                    if copied_step_id is not None:
                        configured_step['id'] = str(copied_step_id)
                        settings_changed = True
                if settings_changed:
                    duplicate.save(update_fields=['settings'])

        return Response(self.get_serializer(duplicate).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='preview-step')
    def preview_step(self, request, pk=None):
        campaign = self.get_object()
        serializer = StepPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        preview, _ = prepare_step_preview(
            campaign, request.user, data['step_id'], data.get('sample_lead'),
        )
        return Response(preview)

    @action(detail=True, methods=['post'], url_path='test-send')
    def test_send(self, request, pk=None):
        campaign = self.get_object()
        serializer = StepPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        preview, account = prepare_step_preview(
            campaign, request.user, data['step_id'], data.get('sample_lead'),
        )
        if account is None:
            return Response({'detail': preview['send_unavailable_reason']}, status=status.HTTP_400_BAD_REQUEST)
        if data.get('preview_digest') and data['preview_digest'] != preview['preview_digest']:
            return Response(
                {'detail': 'The saved email or sender has changed. Preview it again before sending.'},
                status=status.HTTP_409_CONFLICT,
            )
        try:
            dispatch_test_email(account, preview)
        except Exception:
            # Do not expose provider exceptions, credentials or message contents.
            logger.warning('Campaign test email dispatch failed.')
            return Response(
                {'detail': 'The test email could not be confirmed by the sender. Check your connected mailbox.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        return Response({
            'detail': 'Test email sent to your verified email address.',
            'recipient': preview['recipient'],
            'subject': preview['subject'],
        })

    @action(detail=True, methods=['post'])
    def enroll(self, request, pk=None):
        campaign = self.get_object()
        lead_ids = request.data.get('lead_ids', [])
        if not isinstance(lead_ids, list):
            return Response(
                {"error": "lead_ids must be a list of valid UUID strings."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        parsed_ids = []
        seen_ids = set()
        try:
            for lead_id in lead_ids:
                if not isinstance(lead_id, str):
                    raise ValueError("lead_ids must contain UUID strings.")
                parsed = uuid.UUID(lead_id)
                if parsed not in seen_ids:
                    seen_ids.add(parsed)
                    parsed_ids.append(parsed)
        except (ValueError, TypeError, AttributeError):
            return Response(
                {"error": "lead_ids must be a list of valid UUID strings."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from .signals import _update_campaign_counters

        enrolled_count = 0
        if parsed_ids:
            max_attempts = 4 if connection.vendor == "sqlite" else 1
            for attempt in range(max_attempts):
                try:
                    with transaction.atomic():
                        Campaign.objects.select_for_update().only('id').get(pk=campaign.pk)
                        leads = list(
                            Lead.objects.filter(id__in=parsed_ids, organization=request.user.organization)
                        )
                        if leads:
                            lead_ids_found = [lead.id for lead in leads]
                            existing_ids = set(
                                CampaignLead.objects.filter(
                                    campaign=campaign,
                                    lead_id__in=lead_ids_found,
                                ).values_list('lead_id', flat=True)
                            )
                            new_enrollments = [
                                CampaignLead(
                                    campaign=campaign,
                                    lead=lead,
                                    organization=request.user.organization,
                                )
                                for lead in leads
                                if lead.id not in existing_ids
                            ]
                            if new_enrollments:
                                CampaignLead.objects.bulk_create(new_enrollments, ignore_conflicts=True)
                                _update_campaign_counters(campaign)
                                enrolled_count = len(new_enrollments)
                    break
                except OperationalError as exc:
                    if (
                        connection.vendor == "sqlite"
                        and "locked" in str(exc).lower()
                        and attempt + 1 < max_attempts
                    ):
                        time.sleep(0.05 * (attempt + 1))
                        continue
                    raise

        campaign.refresh_from_db(fields=['leads_count'])
        return Response(
            {
                "message": f"Successfully enrolled {enrolled_count} leads.",
                "total_enrolled": campaign.leads_count,
            },
            status=status.HTTP_200_OK
        )

    @action(detail=True, methods=['post'])
    def launch(self, request, pk=None):
        """
        Activates the campaign and triggers an immediate processing pass.
        In dev, this works without a separate Celery worker when eager mode is enabled.
        """
        from django.conf import settings as django_settings
        from .tasks import process_active_leads, process_active_leads_once

        campaign = self.get_object()

        if campaign.connected_account_id:
            # Fetch the account using unscoped query to avoid TenantManager hiding it
            from .models import ConnectedEmailAccount
            try:
                account = ConnectedEmailAccount._default_manager.get(id=campaign.connected_account_id)
            except ConnectedEmailAccount.DoesNotExist:
                return Response(
                    {
                        "error": "Connected email account not found. Please reconnect your sender account in Settings.",
                        "campaign_id": str(campaign.id),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Verify the account belongs to the same organization
            if account.organization_id != request.user.organization_id:
                return Response(
                    {
                        "error": "Selected sender account belongs to another organization.",
                        "campaign_id": str(campaign.id),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Ownership check: allow if connected_by matches OR if connected_by is not set (legacy)
            user_email = (request.user.email or '').lower()
            owned_by_user = (
                account.connected_by_id == request.user.id
                or account.connected_by_id is None  # Legacy accounts without per-user tracking
                or (account.email_address or '').lower() == user_email
            )
            if not owned_by_user:
                return Response(
                    {
                        "error": "Selected sender account belongs to another user. "
                                 "Choose your own connected email account before launch.",
                        "campaign_id": str(campaign.id),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        if not campaign.steps.exists():
            return Response(
                {
                    "error": "Campaign has no sequence steps. Add at least one step before launching.",
                    "campaign_id": str(campaign.id),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        enrolled_count = campaign.leads_count
        if enrolled_count == 0:
            return Response(
                {
                    "error": "No leads enrolled. Add leads before launching.",
                    "campaign_id": str(campaign.id),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if campaign.status != 'ACTIVE':
            campaign.status = 'ACTIVE'
            campaign.save(update_fields=['status'])

        immediate_processed = 0
        if django_settings.CELERY_TASK_ALWAYS_EAGER:
            # Keep launch endpoint responsive; run only a bounded number of immediate passes.
            immediate_passes = max(0, int(getattr(django_settings, 'LAUNCH_IMMEDIATE_PASSES', 1)))
            for _ in range(immediate_passes):
                processed = process_active_leads_once(campaign_id=campaign.id)
                immediate_processed += processed
                if processed == 0:
                    break
        else:
            # Run one in-process pass for this campaign so due steps (including SMS)
            # can execute even when a worker queue is delayed or misconfigured.
            immediate_processed = process_active_leads_once(campaign_id=campaign.id)
            process_active_leads.delay()

        return Response(
            {
                "message": "Campaign launched. Processing queue triggered.",
                "campaign_id": str(campaign.id),
                "enrolled_leads": enrolled_count,
                "immediate_processed": immediate_processed,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'])
    def pause(self, request, pk=None):
        campaign = self.get_object()

        if campaign.status != 'ACTIVE':
            return Response(
                {
                    "error": "Only active campaigns can be paused.",
                    "campaign_id": str(campaign.id),
                    "status": campaign.status,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        campaign.status = 'PAUSED'
        campaign.save(update_fields=['status'])

        return Response(
            {
                "message": "Campaign paused.",
                "campaign_id": str(campaign.id),
                "status": campaign.status,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'])
    def resume(self, request, pk=None):
        from .tasks import process_active_leads

        campaign = self.get_object()

        if campaign.status != 'PAUSED':
            return Response(
                {
                    "error": "Only paused campaigns can be resumed.",
                    "campaign_id": str(campaign.id),
                    "status": campaign.status,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        campaign.status = 'ACTIVE'
        campaign.save(update_fields=['status'])
        process_active_leads.delay()

        return Response(
            {
                "message": "Campaign resumed. Processing queue triggered.",
                "campaign_id": str(campaign.id),
                "status": campaign.status,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['get'])
    def metrics(self, request, pk=None):
        """Get comprehensive campaign performance metrics in a single aggregate query."""
        campaign = self.get_object()
        stats = campaign.enrolled_leads.aggregate(
            total=Count('id'),
            active=Count('id', filter=Q(status='ACTIVE')),
            replied=Count('id', filter=human_reply_filter()),
            bounced=Count('id', filter=Q(status='BOUNCED')),
            opened=Count('id', filter=Q(last_opened_at__isnull=False)),
            clicked=Count('id', filter=Q(last_clicked_at__isnull=False)),
        )
        total = stats['total']

        if total == 0:
            return Response({
                'total_leads': 0,
                'active': 0,
                'replied': 0,
                'bounced': 0,
                'opened': 0,
                'clicked': 0,
                'engagement_rate': 0,
                'conversion_rate': 0,
                'click_through_rate': 0,
            })

        active = stats['active']
        replied = stats['replied']
        bounced = stats['bounced']
        opened = stats['opened']
        clicked = stats['clicked']

        return Response({
            'campaign_id': str(campaign.id),
            'campaign_name': campaign.name,
            'total_leads': total,
            'active': active,
            'replied': replied,
            'bounced': bounced,
            'opened': opened,
            'clicked': clicked,
            'engagement_rate': round((opened / total * 100) if total > 0 else 0, 2),
            'conversion_rate': round((replied / total * 100) if total > 0 else 0, 2),
            'click_through_rate': round((clicked / total * 100) if total > 0 else 0, 2),
        })

    @action(detail=True, methods=['get'])
    def leads(self, request, pk=None):
        """Get paginated list of enrolled leads with metrics."""
        campaign = self.get_object()
        status_filter = (request.query_params.get('status') or '').strip().upper()
        if status_filter and status_filter not in dict(CampaignLead.STATUS_CHOICES):
            return Response(
                {'error': 'status must be one of: ' + ', '.join(dict(CampaignLead.STATUS_CHOICES)) + '.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            limit = min(max(int(request.query_params.get('limit', 50)), 1), 200)
            offset = max(int(request.query_params.get('offset', 0)), 0)
        except (TypeError, ValueError):
            return Response({'error': 'limit and offset must be integers.'}, status=status.HTTP_400_BAD_REQUEST)

        leads_qs = campaign.enrolled_leads.select_related('lead', 'current_step').order_by('-updated_at')

        if status_filter:
            leads_qs = leads_qs.filter(status=status_filter)

        total = leads_qs.count()
        leads_data = []

        for cl in leads_qs[offset:offset+limit]:
            leads_data.append({
                'lead_id': str(cl.lead.id),
                'email': cl.lead.email,
                'status': cl.status,
                'reply_classification': cl.reply_classification,
                'current_step': cl.current_step.step_order if cl.current_step else None,
                'last_sent_message_id': cl.last_sent_message_id,
                'last_opened_at': cl.last_opened_at.isoformat() if cl.last_opened_at else None,
                'last_clicked_at': cl.last_clicked_at.isoformat() if cl.last_clicked_at else None,
                'last_replied_at': cl.last_replied_at.isoformat() if cl.last_replied_at else None,
                'next_execution': cl.next_execution_time.isoformat() if cl.next_execution_time else None,
            })

        return Response({
            'campaign_id': str(campaign.id),
            'total_leads': total,
            'offset': offset,
            'limit': limit,
            'leads': leads_data,
        })

    @action(detail=True, methods=['post'])
    def process_now(self, request, pk=None):
        """Immediately process all pending leads in the campaign."""
        from .tasks import process_active_leads_once

        campaign = self.get_object()

        if campaign.status != 'ACTIVE':
            return Response(
                {
                    "error": "Campaign must be active to process leads.",
                    "campaign_id": str(campaign.id),
                    "status": campaign.status,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        processed = process_active_leads_once(campaign_id=campaign.id)

        return Response(
            {
                "success": True,
                "processed_leads": processed,
                "message": f"Processed {processed} campaign leads immediately.",
            },
            status=status.HTTP_200_OK,
        )

class SequenceStepViewSet(viewsets.ModelViewSet):
    serializer_class = SequenceStepSerializer
    queryset = SequenceStep.objects.all()
    throttle_classes = (TenantRateThrottle,)
    manager_actions = frozenset({'create', 'update', 'partial_update', 'destroy'})

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.action in self.manager_actions:
            permissions.append(IsOrgManager())
        return permissions

    def get_queryset(self):
        return SequenceStep.objects.filter(organization=self.request.user.organization)

    def perform_create(self, serializer):
        try:
            campaign_id = uuid.UUID(str(self.kwargs.get('campaign_pk')))
        except ValueError:
            raise DRFValidationError({'campaign_pk': 'Invalid campaign id.'}) from None

        organization = self.request.user.organization
        campaign = get_object_or_404(Campaign, id=campaign_id, organization=organization)
        serializer.save(campaign=campaign, organization=organization)

class EmailTemplateViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, IsEmailVerified]
    serializer_class = EmailTemplateSerializer
    queryset = EmailTemplate.objects.all()
    throttle_classes = (TenantRateThrottle,)
    manager_actions = frozenset({'create', 'update', 'partial_update', 'destroy'})

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.action in self.manager_actions:
            permissions.append(IsOrgManager())
        return permissions

    def get_queryset(self):
        return EmailTemplate.objects.filter(organization=self.request.user.organization)

    def perform_create(self, serializer):
        serializer.save(organization=self.request.user.organization)

    @action(detail=True, methods=['post'])
    def use(self, request, pk=None):
        # Atomic increment so concurrent inserts can't lose an update the
        # way a client-calculated usage_count + 1 PATCH could. get_object()
        # goes through get_queryset(), so other orgs' templates 404.
        template = self.get_object()
        EmailTemplate.objects.filter(pk=template.pk).update(
            usage_count=F('usage_count') + 1
        )
        template.refresh_from_db(fields=['usage_count'])
        return Response(self.get_serializer(template).data)

from rest_framework.views import APIView
from django.utils import timezone
from django.conf import settings as django_settings
from pathlib import Path

def _advance_tracking_condition_if_eligible(campaign_lead_id, campaign_id, expected_channel_type, now):
    """Advance CONDITION_OPEN / CONDITION_CLICK only while campaign and lead are active and subscribed."""
    from .tasks import _execute_condition_click_step, _execute_condition_open_step

    with transaction.atomic():
        campaign = (
            Campaign.objects.all_tenants()
            .select_for_update()
            .filter(id=campaign_id)
            .first()
        )
        if campaign is None or campaign.status != 'ACTIVE':
            return False
        locked = (
            CampaignLead.objects.all_tenants()
            .select_for_update()
            .filter(id=campaign_lead_id, campaign_id=campaign_id)
            .first()
        )
        if locked is None or locked.status not in ('ENROLLED', 'ACTIVE'):
            return False
        if locked.lead.global_unsubscribe:
            return False
        step = locked.current_step
        if not step or step.channel_type != expected_channel_type:
            return False
        locked.campaign = campaign
        if expected_channel_type == 'CONDITION_OPEN':
            _execute_condition_open_step(locked, step, now=now)
        else:
            _execute_condition_click_step(locked, step, now=now)
        return True


class WebhookView(APIView):
    """
    Receives webhooks from email service provider (e.g. SendGrid/Mailgun)
    to track opens, clicks, bounces.

    The caller proves it is our provider with the WEBHOOK_SECRET, sent as the
    X-Webhook-Secret header or a ?token= query parameter (for providers that
    only let you configure a URL). Without it anyone could mark any lead as
    bounced or replied, in every organization.
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    @staticmethod
    def _extract_bounce_details(payload):
        bounce_payload = payload.get('bounce')
        if not isinstance(bounce_payload, dict):
            bounce_payload = {}

        bounce_type = (
            payload.get('bounce_type')
            or bounce_payload.get('type')
            or bounce_payload.get('bounce_type')
            or payload.get('type')
            or ''
        )
        bounce_code = (
            payload.get('code')
            or bounce_payload.get('code')
            or bounce_payload.get('smtp_code')
            or bounce_payload.get('status')
            or ''
        )
        bounce_reason = (
            payload.get('reason')
            or payload.get('description')
            or bounce_payload.get('reason')
            or bounce_payload.get('description')
            or bounce_payload.get('detail')
            or payload.get('message')
            or ''
        )

        return {
            'bounce_type': str(bounce_type).strip().lower() or None,
            'bounce_code': str(bounce_code).strip() or None,
            'bounce_reason': str(bounce_reason).strip() or None,
        }
    
    def post(self, request, *args, **kwargs):
        provided = request.headers.get('X-Webhook-Secret') or request.query_params.get('token')
        if not _secret_matches(getattr(django_settings, 'WEBHOOK_SECRET', ''), provided):
            return Response({'detail': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)

        if not isinstance(request.data, dict):
            return Response(
                {'detail': 'Webhook payload must be a JSON object.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_event = request.data.get('event') or ''
        if not isinstance(raw_event, str):
            return Response(
                {'detail': 'Webhook event must be a string.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        event_type = raw_event.strip().lower()
        lead_email = str(request.data.get('email') or '').strip()
        message_id = request.data.get('message_id') or request.data.get('messageId')
        if is_test_message_id(message_id) or is_test_subject(request.data.get('subject')):
            return Response({'status': 'received'}, status=status.HTTP_200_OK)
        bounce_details = self._extract_bounce_details(request.data)
        
        # Simple MVP tracking
        if event_type and lead_email:
            try:
                tracked_statuses = ['ACTIVE', 'ENROLLED']
                if event_type in {'bounce', 'reply'} and message_id:
                    tracked_statuses.append('FINISHED')

                # Find active campaign lead matching this email
                base_qs = CampaignLead.objects.all_tenants().filter(
                    lead__email__iexact=lead_email,
                    status__in=tracked_statuses,
                )
                cleads = list(base_qs)
                if message_id:
                    # JSON array containment isn't available on SQLite. Only inspect
                    # candidates already scoped to this recipient and status.
                    mid = str(message_id).strip().strip('<>')
                    if not mid:
                        return Response({'detail': 'Invalid message ID'}, status=400)
                    cleads = [
                        cl for cl in cleads
                        if mid in cl.message_ids() or mid in cl.gmail_references
                    ]

                now = timezone.now()
                from campaigns.tasks import (
                    _campaign_tracking_enabled,
                    _handle_detected_campaign_reply,
                    _mark_campaign_lead_bounced,
                    _queue_outgoing_webhook,
                )

                for cl in cleads:
                    if event_type == 'bounce':
                        _mark_campaign_lead_bounced(
                            cl,
                            now=now,
                            bounce_type=bounce_details['bounce_type'],
                            bounce_code=bounce_details['bounce_code'],
                            bounce_reason=bounce_details['bounce_reason'],
                        )
                    elif event_type == 'reply':
                        reply_text = (
                            request.data.get('body')
                            or request.data.get('text')
                            or request.data.get('snippet')
                            or request.data.get('message')
                            or ''
                        )
                        _handle_detected_campaign_reply(cl, now=now, reply_text=str(reply_text))
                    elif event_type == 'open' and _campaign_tracking_enabled(cl.campaign, 'track_opens'):
                        cl.last_opened_at = now
                        cl.save(update_fields=['last_opened_at'])
                        transaction.on_commit(
                            lambda cl=cl, now=now: _queue_outgoing_webhook(cl, 'email.opened', now=now)
                        )
                        _advance_tracking_condition_if_eligible(cl.id, cl.campaign_id, 'CONDITION_OPEN', now)
                    elif event_type == 'click' and _campaign_tracking_enabled(cl.campaign, 'track_clicks'):
                        cl.last_clicked_at = now
                        cl.save(update_fields=['last_clicked_at'])
                        transaction.on_commit(
                            lambda cl=cl, now=now: _queue_outgoing_webhook(cl, 'email.clicked', now=now)
                        )
                        _advance_tracking_condition_if_eligible(cl.id, cl.campaign_id, 'CONDITION_CLICK', now)
            except Exception as e:
                logger.exception(
                    'Webhook processing error for event=%s email=%s: %s',
                    event_type,
                    lead_email,
                    e,
                )
                
                return Response(
                    {"error": "Webhook processing failed"},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
                            
        return Response({"status": "received"}, status=status.HTTP_200_OK)

class DashboardAnalyticsView(APIView):
    """
    Returns high-level aggregated metrics for the analytics page.
    Accepts ?days=N query param (default 30).
    """
    permission_classes = [IsAuthenticated, IsEmailVerified]

    def get(self, request, *args, **kwargs):
        from django.utils import timezone
        from datetime import datetime, time, timedelta, timezone as dt_timezone
        from django.db.models import Count, Sum
        from django.db.models.functions import Coalesce, TruncDate

        org = getattr(request.user, 'organization', None)
        if org is None:
            return Response(
                {'detail': 'Organization context required for analytics.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        days_param = request.query_params.get('days', 30)
        try:
            days = int(days_param)
        except (TypeError, ValueError):
            days = 30
        days = max(1, min(days, 365))

        today = timezone.now().astimezone(dt_timezone.utc).date()
        window_start = datetime.combine(
            today - timedelta(days=days - 1),
            time.min,
            tzinfo=dt_timezone.utc,
        )

        # ── Aggregate KPIs using cached counters on Campaign ──
        # Sum cached counters across all campaigns for instant metrics
        campaign_agg = Campaign.objects.filter(organization=org).aggregate(
            emails_sent=Sum('sent_count'),
            opened=Sum('open_count'),
            replied=Sum('reply_count'),
            clicked=Sum('clicked_count'),
            bounced=Sum('bounced_count'),
        )
        
        emails_sent = campaign_agg['emails_sent'] or 0
        opened = campaign_agg['opened'] or 0
        replied = campaign_agg['replied'] or 0
        clicked = campaign_agg['clicked'] or 0
        bounced = campaign_agg['bounced'] or 0

        total_leads = Lead.objects.filter(organization=org).count()
        active_campaigns = Campaign.objects.filter(organization=org, status='ACTIVE').count()

        open_rate = round((opened / emails_sent * 100) if emails_sent > 0 else 0, 1)
        reply_rate = round((replied / emails_sent * 100) if emails_sent > 0 else 0, 1)
        click_rate = round((clicked / emails_sent * 100) if emails_sent > 0 else 0, 1)
        bounce_rate = round((bounced / emails_sent * 100) if emails_sent > 0 else 0, 1)

        # ── Time-series: daily aggregates within the window ──
        # Filter each series independently from window_start (00:00:00 UTC)
        # so older enrollments with recent opens/replies are included.
        sent_statuses = ['ACTIVE', 'FINISHED', 'REPLIED', 'BOUNCED']
        sent_by_day = dict(
            CampaignLead.objects.filter(
                organization=org,
                created_at__gte=window_start,
                status__in=sent_statuses,
            )
            .annotate(day=TruncDate('created_at', tzinfo=dt_timezone.utc))
            .values('day')
            .annotate(count=Count('id'))
            .values_list('day', 'count')
        )
        opened_by_day = dict(
            CampaignLead.objects.filter(
                organization=org,
                last_opened_at__gte=window_start,
            )
            .annotate(day=TruncDate('last_opened_at', tzinfo=dt_timezone.utc))
            .values('day')
            .annotate(count=Count('id'))
            .values_list('day', 'count')
        )
        replied_by_day = dict(
            CampaignLead.objects.annotate(
                reply_day_at=Coalesce('last_human_reply_at', 'last_replied_at'),
            ).filter(
                human_reply_filter(),
                organization=org,
                reply_day_at__gte=window_start,
            )
            .annotate(day=TruncDate('reply_day_at', tzinfo=dt_timezone.utc))
            .values('day')
            .annotate(count=Count('id'))
            .values_list('day', 'count')
        )

        labels = []
        sent_series = []
        opened_series = []
        replied_series = []
        for i in range(days):
            d = today - timedelta(days=days - 1 - i)
            labels.append(d.isoformat())
            sent_series.append(sent_by_day.get(d, 0))
            opened_series.append(opened_by_day.get(d, 0))
            replied_series.append(replied_by_day.get(d, 0))

        # ── Per-campaign breakdown: use cached counters directly ──
        campaign_stats = []
        for c in Campaign.objects.filter(organization=org).order_by('-created_at')[:20]:
            campaign_stats.append({
                'id': str(c.id),
                'name': c.name,
                'status': c.status,
                'enrolled': c.leads_count,
                'sent': c.sent_count,
                'opened': c.open_count,
                'replied': c.reply_count,
                'bounced': c.bounced_count,
            })

        # ── Recent activity (real data) ──
        recent = []
        for cl in (
            CampaignLead.objects
            .filter(organization=org)
            .select_related('lead', 'campaign')
            .order_by('-updated_at')[:10]
        ):
        
            action = cl.status.lower()
            lead_name = cl.lead.email if cl.lead else 'Unknown'
            recent.append({
                'type': f'lead_{action}',
                'description': f'{lead_name} — {action} in {cl.campaign.name}',
                'time': cl.updated_at.isoformat() if cl.updated_at else '',
            })

        return Response({
            'total_leads': total_leads,
            'active_campaigns': active_campaigns,
            'emails_sent': emails_sent,
            'opened': opened,
            'replied': replied,
            'clicked': clicked,
            'bounced': bounced,
            'open_rate': open_rate,
            'reply_rate': reply_rate,
            'click_rate': click_rate,
            'bounce_rate': bounce_rate,
            'time_series': {
                'labels': labels,
                'sent': sent_series,
                'opened': opened_series,
                'replied': replied_series,
            },
            'campaign_stats': campaign_stats,
            'recent_activity': recent,
        })


class CronTickView(APIView):
    """
    POST /api/v1/cron/tick/
    Runs the campaign scheduler once: updates mailbox warm-up limits, sends due
    sequence steps, then polls for replies and bounces. On web-only hosts,
    call it every few minutes from an external scheduler in place of Celery
    worker/beat. Requires the X-Cron-Secret header.
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request, *args, **kwargs):
        from .tasks import (
            check_imap_bounces,
            poll_gmail_for_replies,
            process_active_leads_once,
            update_warmup_limits,
        )

        if not _secret_matches(getattr(django_settings, 'CRON_SECRET', ''), request.headers.get('X-Cron-Secret')):
            return Response({'detail': 'Forbidden'}, status=status.HTTP_403_FORBIDDEN)

        budget = int(getattr(django_settings, 'CRON_TICK_TIME_BUDGET_SECONDS', 60) or 0)
        results = {}
        try:
            results['warmup'] = update_warmup_limits()
        except Exception:
            logger.exception('Cron tick warmup failed')
            results['warmup'] = 'error'
        results['processed_leads'] = process_active_leads_once(time_budget_seconds=budget or None)
        for name, task in (('replies', poll_gmail_for_replies), ('bounces', check_imap_bounces)):
            try:
                results[name] = task()
            except Exception:
                logger.exception('Cron tick %s failed', name)
                results[name] = 'error'
        return Response(results)


from django.http import HttpResponse
from leads.models import Lead
from .utils import read_click_token, verify_unsubscribe_token


def _simple_page(title, message, extra_html=''):
    """Minimal standalone page for links opened from emails (title and message are trusted text)."""
    return (
        '<!DOCTYPE html>'
        '<html lang="en">'
        '<head>'
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{title} | LeadOrbit</title>'
        '<style>body{margin:0;font-family:Inter,system-ui,-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Ubuntu,sans-serif;background:#f8fafc;color:#111827;}'
        '.container{max-width:720px;margin:72px auto;padding:32px;background:#ffffff;border:1px solid #e5e7eb;border-radius:24px;box-shadow:0 20px 80px rgba(15,23,42,.08);}'
        'h1{margin-top:0;font-size:2rem;color:#0f172a;}p{font-size:1rem;line-height:1.7;color:#475569;overflow-wrap:anywhere;}'
        'button{margin-top:12px;border:0;border-radius:999px;background:#1d4ed8;color:#fff;font-weight:700;padding:12px 20px;cursor:pointer;}'
        'a{color:#1d4ed8;}'
        '</style>'
        '</head>'
        f'<body><div class="container"><h1>{title}</h1><p>{message}</p>{extra_html}</div></body>'
        '</html>'
    )


@csrf_exempt
@require_http_methods(['GET', 'HEAD', 'POST'])
def unsubscribe_view(request, lead_id, token):
    """
    Public unsubscribe endpoint for GDPR/CAN-SPAM compliance.

    The signed token in the URL is what authorizes the request, so the view is
    CSRF-exempt: mail providers send RFC 8058 one-click unsubscribes as a bare
    POST, without a CSRF token.
    """
    verified = verify_unsubscribe_token(token)

    if not verified or str(verified) != str(lead_id):
        return HttpResponse(
            "Invalid unsubscribe link",
            status=400,
        )

    try:
        lead = Lead.objects.all_tenants().get(id=lead_id)
    except Lead.DoesNotExist:
        return HttpResponse(
            "Lead not found",
            status=404,
        )

    if request.method != 'POST':
        form = (
            f'<form method="post" action="{escape(request.path)}">'
            '<button type="submit">Confirm unsubscribe</button>'
            '</form>'
        )
        html = _simple_page(
            'Confirm unsubscribe',
            'Please confirm that you want to unsubscribe from future emails sent through LeadOrbit.',
            form,
        )
        return HttpResponse(html, content_type='text/html')

    if not lead.global_unsubscribe:
        lead.global_unsubscribe = True
        lead.save(update_fields=["global_unsubscribe"])

    if request.POST.get("List-Unsubscribe") == "One-Click":
        return HttpResponse(status=200, content_type="text/plain")

    html = _simple_page(
        'Unsubscribed',
        'You have been unsubscribed from all future emails sent through LeadOrbit.',
        '<p>If you received this link by mistake, no further action is needed.</p>',
    )

    return HttpResponse(html, content_type='text/html')

class ClickTrackingView(APIView):
    """
    Unauthenticated endpoint that records an email link click and sends the
    reader on to the link's destination (Issue #259).
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, *args, **kwargs):
        signed_token = request.GET.get('t')
        dest_url = (request.GET.get('dest') or '').strip()

        if not signed_token or not dest_url:
            return HttpResponseBadRequest("Missing tracking parameters.")
        if urllib.parse.urlsplit(dest_url).scheme.lower() not in ('http', 'https'):
            return HttpResponseBadRequest("Unsupported link destination.")

        token = read_click_token(signed_token, dest_url)
        if token is None:
            return HttpResponseBadRequest("Invalid or tampered tracking token.")
        campaign_lead_id, _step_id, destination_verified = token

        try:
            lead = CampaignLead.objects.all_tenants().select_related('campaign', 'current_step').get(id=campaign_lead_id)
            custom_domain_org = getattr(request, 'custom_domain_org', None)
            if custom_domain_org is not None and lead.organization_id != custom_domain_org.id:
                return HttpResponseBadRequest("Invalid or tampered tracking token.")
            from .tasks import _campaign_tracking_enabled

            if _campaign_tracking_enabled(lead.campaign, 'track_clicks'):
                now = timezone.now()
                lead.last_clicked_at = now
                lead.save(update_fields=['last_clicked_at'])
                from .tasks import _queue_outgoing_webhook
                transaction.on_commit(
                    lambda: _queue_outgoing_webhook(lead, 'email.clicked', now=now)
                )

                _advance_tracking_condition_if_eligible(lead.id, lead.campaign_id, 'CONDITION_CLICK', now)
        except (CampaignLead.DoesNotExist, ValidationError):
            pass  # Still send the reader on even if the lead was deleted.

        if destination_verified:
            return HttpResponseRedirect(dest_url)

        # Links in emails sent before destinations were signed can't prove where
        # they lead. Show the destination instead of redirecting blindly, so the
        # endpoint can't be used to dress up phishing links.
        safe_url = escape(dest_url)
        html = _simple_page(
            'Continue to link',
            'This link goes to the address below. Continue only if you expected it.',
            f'<p><a href="{safe_url}" rel="noopener noreferrer">{safe_url}</a></p>',
        )
        return HttpResponse(html, content_type='text/html')


def _validate_public_mail_host(host, port, *, require_resolution=True):
    """Reject loopback, private, link-local, and non-global hosts to prevent SSRF."""
    from .email_rendering import validate_public_mail_host

    validate_public_mail_host(host, port, require_resolution=require_resolution)


def _parse_strict_bool(value, default):
    """Parse boolean request parameters strictly without treating 'false' as truthy."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ('true', '1', 'yes', 'on'):
            return True
        if normalized in ('false', '0', 'no', 'off'):
            return False
    raise ValueError('Invalid boolean flag value.')

def _parse_port(value, default):
    """Parse a TCP port without coercing 0, '', or booleans into defaults."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError('Ports must be between 1 and 65535.')
    if isinstance(value, str):
        value = value.strip()
        if not value:
            raise ValueError('Ports must be between 1 and 65535.')
    return int(value)


class ConnectedAccountTestConnectionView(APIView):
    """POST /api/v1/connected-accounts/test-connection/ — Verify SMTP/IMAP credentials."""
    permission_classes = [IsAuthenticated, IsEmailVerified, IsOrgManager]

    def post(self, request):
        from types import SimpleNamespace
        from .mailbox_service import _connect_imap, _connect_smtp

        data = request.data
        if not isinstance(data, dict):
            return Response(
                {'ok': False, 'detail': 'Request body must be a JSON object.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        smtp_host = str(data.get('smtp_host') or '').strip()
        if not smtp_host:
            return Response(
                {'ok': False, 'detail': 'smtp_host is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            smtp_use_tls = _parse_strict_bool(data.get('smtp_use_tls'), True)
            smtp_use_ssl = _parse_strict_bool(data.get('smtp_use_ssl'), False)
            imap_use_ssl = _parse_strict_bool(data.get('imap_use_ssl'), True)
        except ValueError as exc:
            return Response(
                {'ok': False, 'detail': str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if smtp_use_tls and smtp_use_ssl:
            return Response(
                {'ok': False, 'detail': 'Choose either SMTP SSL or STARTTLS, not both.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not smtp_use_tls and not smtp_use_ssl:
            return Response(
                {'ok': False, 'detail': 'SMTP must use TLS or SSL.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            smtp_port = _parse_port(data.get('smtp_port') , 587)
            imap_port = _parse_port(data.get('imap_port') , 993)
        except (TypeError, ValueError):
            return Response(
                {'ok': False, 'detail': 'Ports must be between 1 and 65535.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not (1 <= smtp_port <= 65535) or not (1 <= imap_port <= 65535):
            return Response(
                {'ok': False, 'detail': 'Ports must be between 1 and 65535.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        imap_host = str(data.get('imap_host') or '').strip()
        try:
            _validate_public_mail_host(smtp_host, smtp_port)
            if imap_host:
                _validate_public_mail_host(imap_host, imap_port)
        except ValueError as exc:
            return Response(
                {'ok': False, 'detail': str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        account_stub = SimpleNamespace(
            email_address=str(data.get('email_address') or data.get('smtp_username') or '').strip(),
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_username=str(data.get('smtp_username') or '').strip(),
            smtp_password=str(data.get('smtp_password') or ''),
            smtp_use_tls=smtp_use_tls,
            smtp_use_ssl=smtp_use_ssl,
            imap_host=imap_host,
            imap_port=imap_port,
            imap_username=str(data.get('imap_username') or '').strip(),
            imap_password=str(data.get('imap_password') or ''),
            imap_use_ssl=imap_use_ssl,
        )

        try:
            smtp_conn = _connect_smtp(account_stub)
            try:
                smtp_conn.quit()
            except Exception:
                pass

            imap_status = 'skipped'
            if account_stub.imap_host:
                imap_conn = _connect_imap(account_stub)
                try:
                    imap_conn.logout()
                except Exception:
                    pass
                imap_status = 'connected'

            return Response(
                {'ok': True, 'smtp': 'connected', 'imap': imap_status},
                status=status.HTTP_200_OK,
            )
        except Exception as exc:
            logger.warning("Mailbox test connection failed (%s)", type(exc).__name__)
            return Response(
                {'ok': False, 'detail': 'Connection test failed. Please verify host, port, and credentials.'},
                status=status.HTTP_400_BAD_REQUEST,
            )


TRANSPARENT_1X1_GIF = (
    b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!'
    b'\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00'
    b'\x00\x02\x02D\x01\x00;'
)


class OpenTrackingView(APIView):
    """GET /api/v1/opens/track/?t=<token> — Record email open and return a 1x1 transparent GIF."""
    authentication_classes = []
    permission_classes = [AllowAny]

    @staticmethod
    def _gif_response():
        response = HttpResponse(TRANSPARENT_1X1_GIF, content_type='image/gif')
        response['Cache-Control'] = 'no-store, no-cache, must-revalidate, private'
        return response

    def get(self, request):
        from django.core.exceptions import ValidationError
        from django.db import transaction
        from django.utils import timezone
        from .tasks import _campaign_tracking_enabled, _queue_outgoing_webhook
        from .utils import read_open_token

        token = request.GET.get('t', '')
        parsed = read_open_token(token) if token else None
        if not parsed:
            return self._gif_response()

        campaign_lead_id, _step_id = parsed
        try:
            lead = CampaignLead.objects.all_tenants().select_related('campaign', 'current_step', 'organization').get(
                id=campaign_lead_id
            )
            custom_org = getattr(request, 'custom_domain_org', None)
            if custom_org is not None and lead.organization_id != custom_org.id:
                return self._gif_response()

            if _campaign_tracking_enabled(lead.campaign, 'track_opens'):
                now = timezone.now()
                lead.last_opened_at = now
                lead.save(update_fields=['last_opened_at'])

                transaction.on_commit(
                    lambda: _queue_outgoing_webhook(lead, 'email.opened', now=now)
                )

                _advance_tracking_condition_if_eligible(lead.id, lead.campaign_id, 'CONDITION_OPEN', now)
        except (CampaignLead.DoesNotExist, ValidationError):
            pass

        return self._gif_response()
