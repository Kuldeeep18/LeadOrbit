import itertools
import logging
import re
import uuid
from base64 import urlsafe_b64decode
from datetime import datetime, time, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from email import message_from_bytes, message_from_string
from unittest.mock import DEFAULT, MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlparse

from bs4 import BeautifulSoup
from django.core import signing
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.test import Client, SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase, APIRequestFactory, force_authenticate

from campaigns.models import (
    Campaign, CampaignDailySendCount, CampaignLead, ConnectedEmailAccount,
    DailySendCount, MailboxDailySendCount, SequenceStep,
)
from campaigns.fields import decrypt_mailbox_credential, encrypt_mailbox_credential
from campaigns.ai import _apply_merge_tags, personalize_email
from campaigns.email_rendering import build_email_bodies, html_to_text, plain_text_to_html
from campaigns.gmail_service import check_for_replies, send_gmail
from campaigns.mailbox_service import (
    BOUNCE_FROM_KEYWORDS,
    BOUNCE_SUBJECT_KEYWORDS,
    find_imap_bounce_candidates,
    send_smtp_email,
)
from campaigns.tasks import (
    _advance_to_next_step,
    _detect_reply_for_campaign_lead,
    _execute_condition_event_step,
    _execute_condition_reply_step,
    _reserve_daily_send,
    check_imap_bounces,
    _get_campaign_steps,
    poll_gmail_for_replies,
    process_active_leads,
    process_active_leads_once,
    rewrite_email_links,
    send_email_step,
    update_warmup_limits,
)
from campaigns.utils import generate_click_token, generate_unsubscribe_token
from campaigns.views import SequenceStepViewSet
from leads.models import BlockedDomain, Lead
from tenants.models import Organization
from users.models import User


NON_OBJECT_JSON = (b'[]', b'[1]', b'""', b'"invalid"', b'0', b'7', b'1.5', b'true', b'false', b'null')


def supported_bodies(data):
    return (
        {'data': data, 'format': 'json'},
        {'data': urlencode(data), 'content_type': 'application/x-www-form-urlencoded'},
        {'data': data, 'format': 'multipart'},
    )


def assert_safe_oauth_log(case, logs, event, diagnostic, *sensitive):
    for record, message in zip(logs.records, logs.output):
        case.assertIsNone(record.exc_info)
        case.assertIsNone(record.exc_text)
        for value in sensitive:
            case.assertNotIn(value, message)
            case.assertNotIn(value, repr(record.args))
    case.assertIn((diagnostic,), [r.args for r in logs.records if event in r.getMessage()])


class OAuthLogAssertionTests(SimpleTestCase):
    def test_unrelated_duration_cannot_supply_exchange_status(self):
        logger = logging.getLogger(__name__)
        with self.assertLogs(logger, level='ERROR') as logs:
            logger.error('Token exchange failed (HTTP %s)', 403)
            logger.error('Unrelated elapsed time 1400 ms')
        assert_safe_oauth_log(self, logs, 'Token exchange', 403)
        with self.assertRaises(AssertionError):
            assert_safe_oauth_log(self, logs, 'Token exchange', 400)


class FallbackMergeTagTests(SimpleTestCase):
    def setUp(self):
        self.lead = SimpleNamespace(
            first_name='', last_name=None, company='  ', email='casey@example.test',
            custom_variables={'Team Size': 0, 'Subscribed': False, 'Region': None},
        )

    @override_settings(AI_PROVIDER='none')
    def test_personalization_renders_fallbacks_in_subject_and_body(self):
        subject, body = personalize_email(
            "Hi {{ first_name | default: 'there' }}",
            'Hello {{ company || "your team" }} from {{ email || "unknown" }}.',
            self.lead,
        )
        self.assertEqual(subject, 'Hi there')
        self.assertEqual(body, 'Hello your team from casey@example.test.')

    def test_nonblank_standard_and_custom_values_take_precedence(self):
        self.lead.first_name = 'Casey'
        self.assertEqual(
            _apply_merge_tags(
                "{{ firstName || 'friend' }}: {{ team_size | default: 'unknown' }}"
                " ({{ subscribed || 'unknown' }})",
                self.lead,
            ),
            'Casey: 0 (False)',
        )

    def test_missing_values_and_quoted_literals(self):
        cases = [
            ("{{ region | default: 'local' }}", 'local'),
            ('{{ missing || "" }}', ''),
            (r"{{ lastName || 'it\'s {{ literal }}' }}", "it's {{ literal }}"),
            (r'{{ missing | default: "say \"hello\" \\ team" }}', r'say "hello" \ team'),
        ]
        for template, expected in cases:
            with self.subTest(template=template):
                self.assertEqual(_apply_merge_tags(template, self.lead), expected)

    def test_plain_and_malformed_tags_keep_existing_behavior(self):
        template = "{{first_name}}|{{missing}}|{{ first_name || unquoted }}|{{lastName | other: 'x'}}"
        self.assertEqual(
            _apply_merge_tags(template, self.lead),
            "|{{missing}}|{{ first_name || unquoted }}|{{lastName | other: 'x'}}",
        )


@override_settings(GEMINI_API_KEY='')
class CampaignWorkflowTests(APITestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name='Acme')
        self.user = User.objects.create_user(
            email='owner@acme.test',
            password='StrongPass123!',
            organization=self.organization,
            role='ADMIN',
        )
        self.client.force_authenticate(self.user)

    def _post_webhook(self, payload):
        with self.settings(WEBHOOK_SECRET='hook-secret'):
            return self.client.post(
                '/api/v1/webhooks/email/',
                payload,
                format='json',
                HTTP_X_WEBHOOK_SECRET='hook-secret',
            )

    def _create_tracking_campaign_lead(
        self,
        name,
        email,
        settings,
        channel_type='EMAIL',
        template_body='Visit https://example.test/resource',
    ):
        sender = name.lower().replace(' ', '-') + '@acme.test'
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address=sender,
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign = Campaign.objects.create(
            organization=self.organization,
            name=name,
            status='ACTIVE',
            settings=settings,
            connected_account=account,
        )
        step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type=channel_type,
            delay_minutes=0,
            template_subject='Tracking test',
            template_body=template_body,
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email=email,
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
        )
        return campaign, campaign_lead, step

    def _send_with_mocks(self, campaign_lead, step, send_result='message-id'):
        side_effect = send_result if isinstance(send_result, Exception) else None
        return_value = None if side_effect else send_result
        with patch(
            'campaigns.tasks.personalize_email', return_value=('Subject', 'Body'),
        ), patch(
            'campaigns.tasks.send_gmail', return_value=return_value, side_effect=side_effect,
        ) as send_email:
            send_email_step(campaign_lead.id, step.id)
        return send_email

    def _daily_count(self, organization=None):
        row = DailySendCount.objects.filter(
            organization=organization or self.organization, date=timezone.now().date(),
        ).first()
        return row.count if row else 0

    def test_organization_daily_send_limit_defaults_to_1000(self):
        self.assertEqual(Organization.objects.create(name='Fresh org').global_daily_send_limit, 1000)

    def test_webhook_rejects_non_object_json_bodies(self):
        for payload in ([], 'ping', 42, True):
            with self.subTest(payload=payload):
                response = self._post_webhook(payload)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_webhook_rejects_non_string_event(self):
        response = self._post_webhook({'event': ['open'], 'email': 'lead@acme.test'})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_campaign_leads_rejects_unknown_status_filter(self):
        campaign, _, _ = self._create_tracking_campaign_lead(
            'Status filter', 'status-filter@recipient.test', {},
        )
        url = f'/api/v1/campaigns/{campaign.id}/leads/'
        for value in ('NOPE', 'active-ish', "ACTIVE' OR '1'='1"):
            with self.subTest(status=value):
                response = self.client.get(url, {'status': value})
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # Valid values still work, including lower-case from the frontend.
        for value in ('ACTIVE', 'active', 'ENROLLED'):
            with self.subTest(status=value):
                response = self.client.get(url, {'status': value})
                self.assertEqual(response.status_code, status.HTTP_200_OK)
        response = self.client.get(url, {'status': 'ACTIVE'})
        self.assertEqual(response.data['total_leads'], 1)

    def test_reserve_daily_send_stops_at_the_limit(self):
        self.organization.global_daily_send_limit = 2
        self.organization.save(update_fields=['global_daily_send_limit'])

        results = [_reserve_daily_send(self.organization) for _ in range(3)]

        self.assertEqual(results, [True, True, False])
        self.assertEqual(self._daily_count(), 2)

    def test_daily_limit_is_shared_by_all_campaigns_of_the_organization(self):
        self.organization.global_daily_send_limit = 2
        self.organization.save(update_fields=['global_daily_send_limit'])
        leads = [
            self._create_tracking_campaign_lead(f'Limit {n}', f'limit-{n}@recipient.test', {})
            for n in 'ABC'
        ]

        sent = [self._send_with_mocks(clead, step).called for _, clead, step in leads]

        self.assertEqual(sent, [True, True, False])
        _, blocked_lead, blocked_step = leads[2]
        blocked_lead.refresh_from_db()
        self.assertEqual(blocked_lead.status, 'ACTIVE')
        self.assertEqual(blocked_lead.current_step_id, blocked_step.id)
        tomorrow = timezone.now().date() + timedelta(days=1)
        self.assertEqual(blocked_lead.next_execution_time.date(), tomorrow)
        self.assertEqual(blocked_lead.next_execution_time.hour, 0)

    def test_deferred_lead_is_sent_when_a_new_day_starts(self):
        self.organization.global_daily_send_limit = 1
        self.organization.save(update_fields=['global_daily_send_limit'])
        DailySendCount.objects.create(
            organization=self.organization,
            date=timezone.now().date() - timedelta(days=1),
            count=1,
        )
        _, clead, step = self._create_tracking_campaign_lead('Next day', 'next-day@recipient.test', {})

        self.assertTrue(self._send_with_mocks(clead, step).called)
        self.assertEqual(self._daily_count(), 1)

    def test_warmup_advances_by_calendar_day_and_ignores_repeated_runs(self):
        campaign, _, _ = self._create_tracking_campaign_lead('Warmup', 'warmup@recipient.test', {})
        account = campaign.connected_account
        now = timezone.now()
        ConnectedEmailAccount.objects.filter(pk=account.pk).update(
            **ConnectedEmailAccount.initial_warmup_fields(self.organization.global_daily_send_limit),
        )
        self.assertEqual(update_warmup_limits(), 0)

        for elapsed_days, expected_day, expected_limit, enabled in (
            (1, 2, 15, True),
            (5, 6, 85, True),
            (13, 14, 1000, False),
        ):
            with patch('campaigns.tasks.timezone.now', return_value=now + timedelta(days=elapsed_days)):
                self.assertEqual(update_warmup_limits(), 1)
                self.assertEqual(update_warmup_limits(), 0)
            account.refresh_from_db()
            self.assertEqual(account.warmup_day, expected_day)
            self.assertEqual(account.daily_send_limit, expected_limit)
            self.assertEqual(account.warmup_enabled, enabled)

    def test_warmup_stops_at_a_lower_ceiling(self):
        self.organization.global_daily_send_limit = 12
        self.organization.save(update_fields=['global_daily_send_limit'])
        campaign, _, _ = self._create_tracking_campaign_lead('Low ceiling', 'low@recipient.test', {})
        account = campaign.connected_account
        ConnectedEmailAccount.objects.filter(pk=account.pk).update(
            warmup_enabled=True,
            warmup_start_date=timezone.now().date() - timedelta(days=1),
            warmup_day=1,
            daily_send_limit=10,
        )
        self.assertEqual(update_warmup_limits(), 1)
        account.refresh_from_db()
        self.assertEqual(account.warmup_day, 2)
        self.assertEqual(account.daily_send_limit, 12)
        self.assertFalse(account.warmup_enabled)

    def test_mailbox_quota_defers_sends_and_releases_failed_reservations(self):
        first, first_lead, first_step = self._create_tracking_campaign_lead(
            'First mailbox', 'first@recipient.test', {},
        )
        second, second_lead, second_step = self._create_tracking_campaign_lead(
            'Other mailbox', 'other@recipient.test', {},
        )
        account = first.connected_account
        ConnectedEmailAccount.objects.filter(pk=account.pk).update(daily_send_limit=1)
        self._send_with_mocks(first_lead, first_step, send_result=RuntimeError('provider down'))
        self.assertEqual(MailboxDailySendCount.objects.get(mailbox=account).count, 0)
        self.assertEqual(self._daily_count(), 0)

        first_lead.next_execution_time = timezone.now()
        first_lead.save(update_fields=['next_execution_time'])
        self.assertTrue(self._send_with_mocks(first_lead, first_step).called)

        second.connected_account = account
        second.save(update_fields=['connected_account'])
        self.assertFalse(self._send_with_mocks(second_lead, second_step).called)
        second_lead.refresh_from_db()
        self.assertEqual(second_lead.next_execution_time.date(), timezone.now().date() + timedelta(days=1))
        self.assertEqual(MailboxDailySendCount.objects.get(mailbox=account).count, 1)
        self.assertEqual(self._daily_count(), 1)

    def test_campaign_daily_limit_defers_sends_and_releases_failed_reservations(self):
        campaign, first_lead, step = self._create_tracking_campaign_lead(
            'Limited campaign', 'camp-first@recipient.test', {'daily_limit': 1},
        )
        second_contact = Lead.objects.create(
            organization=self.organization,
            email='camp-second@recipient.test',
            first_name='Second',
        )
        second_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=second_contact,
            current_step=step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
        )
        other_campaign, other_lead, other_step = self._create_tracking_campaign_lead(
            'Unblocked campaign', 'other-camp@recipient.test', {'daily_limit': 2},
        )
        other_campaign.connected_account = campaign.connected_account
        other_campaign.save(update_fields=['connected_account'])

        account = campaign.connected_account
        ConnectedEmailAccount.objects.filter(pk=account.pk).update(daily_send_limit=5)
        self._send_with_mocks(first_lead, step, send_result=RuntimeError('provider down'))
        self.assertEqual(CampaignDailySendCount.objects.get(campaign=campaign).count, 0)
        self.assertEqual(MailboxDailySendCount.objects.get(mailbox=account).count, 0)
        self.assertEqual(self._daily_count(), 0)

        first_lead.next_execution_time = timezone.now()
        first_lead.save(update_fields=['next_execution_time'])
        self.assertTrue(self._send_with_mocks(first_lead, step).called)
        self.assertEqual(CampaignDailySendCount.objects.get(campaign=campaign).count, 1)

        # Second lead on the capped campaign is deferred to tomorrow without consuming mailbox/org quota.
        self.assertFalse(self._send_with_mocks(second_lead, step).called)
        second_lead.refresh_from_db()
        self.assertEqual(second_lead.next_execution_time.date(), timezone.now().date() + timedelta(days=1))
        self.assertEqual(CampaignDailySendCount.objects.get(campaign=campaign).count, 1)
        self.assertEqual(MailboxDailySendCount.objects.get(mailbox=account).count, 1)
        self.assertEqual(self._daily_count(), 1)

        # Another campaign sharing the same org and mailbox is not blocked.
        self.assertTrue(self._send_with_mocks(other_lead, other_step).called)
        self.assertEqual(CampaignDailySendCount.objects.get(campaign=other_campaign).count, 1)
        self.assertEqual(MailboxDailySendCount.objects.get(mailbox=account).count, 2)
        self.assertEqual(self._daily_count(), 2)

    def test_campaign_usage_is_tracked_before_daily_limit_is_set(self):
        campaign, first_lead, step = self._create_tracking_campaign_lead(
            'Initially unlimited', 'unlimited-first@recipient.test', {},
        )
        second_contact = Lead.objects.create(
            organization=self.organization,
            email='unlimited-second@recipient.test',
        )
        second_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=second_contact,
            current_step=step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
        )

        self.assertTrue(self._send_with_mocks(first_lead, step).called)
        self.assertEqual(CampaignDailySendCount.objects.get(campaign=campaign).count, 1)

        campaign.settings = {'daily_limit': 1}
        campaign.save(update_fields=['settings'])

        self.assertFalse(self._send_with_mocks(second_lead, step).called)
        second_lead.refresh_from_db()
        self.assertEqual(second_lead.next_execution_time.date(), timezone.now().date() + timedelta(days=1))
        self.assertEqual(CampaignDailySendCount.objects.get(campaign=campaign).count, 1)

    def test_campaign_serializer_validates_daily_limit(self):
        from campaigns.serializers import CampaignSerializer

        for valid_settings in ({}, {'daily_limit': None}, {'daily_limit': 1}, {'daily_limit': 100}):
            serializer = CampaignSerializer(data={'name': 'Valid', 'settings': valid_settings})
            self.assertTrue(serializer.is_valid(), serializer.errors)

        for invalid_settings in (
            'not-a-dict',
            {'daily_limit': 0},
            {'daily_limit': -5},
            {'daily_limit': True},
            {'daily_limit': '10'},
            {'daily_limit': 1.5},
        ):
            serializer = CampaignSerializer(data={'name': 'Invalid', 'settings': invalid_settings})
            self.assertFalse(serializer.is_valid(), f"Expected invalid: {invalid_settings!r}")
            self.assertIn('settings', serializer.errors)

    def test_daily_limit_is_counted_per_organization(self):
        self.organization.global_daily_send_limit = 1
        self.organization.save(update_fields=['global_daily_send_limit'])
        full_org = Organization.objects.create(name='Full org', global_daily_send_limit=1)
        quiet_org = Organization.objects.create(name='Quiet org', global_daily_send_limit=5)
        today = timezone.now().date()
        DailySendCount.objects.create(organization=full_org, date=today, count=1)
        DailySendCount.objects.create(organization=quiet_org, date=today, count=0)
        _, clead, step = self._create_tracking_campaign_lead('Own org', 'own-org@recipient.test', {})

        self.assertTrue(self._send_with_mocks(clead, step).called)
        self.assertEqual(self._daily_count(), 1)
        self.assertEqual(self._daily_count(full_org), 1)
        self.assertEqual(self._daily_count(quiet_org), 0)

    def test_failed_send_does_not_use_up_the_daily_limit(self):
        self.organization.global_daily_send_limit = 1
        self.organization.save(update_fields=['global_daily_send_limit'])
        _, clead, step = self._create_tracking_campaign_lead('Failing', 'failing@recipient.test', {})

        self._send_with_mocks(clead, step, send_result=RuntimeError('smtp down'))

        self.assertEqual(self._daily_count(), 0)
        clead.refresh_from_db()
        clead.next_execution_time = timezone.now() - timedelta(minutes=1)
        clead.save(update_fields=['next_execution_time'])
        self.assertTrue(self._send_with_mocks(clead, step).called)
        self.assertEqual(self._daily_count(), 1)

    def test_send_email_step_only_rewrites_links_when_click_tracking_enabled(self):
        cases = (
            ('Click tracking disabled', {'track_clicks': False}, False),
            ('Click tracking enabled', {'track_clicks': True}, True),
            ('Click tracking default', {}, True),
        )

        for name, settings, should_rewrite in cases:
            with self.subTest(name=name):
                _, campaign_lead, step = self._create_tracking_campaign_lead(
                    name,
                    f'{name.lower().replace(" ", "-")}@recipient.test',
                    settings,
                    template_body='Visit https://example.test/resource',
                )
                with patch(
                    'campaigns.tasks.personalize_email',
                    return_value=('Tracking test', 'Visit https://example.test/resource'),
                ), patch(
                    'campaigns.tasks.rewrite_email_links',
                    wraps=rewrite_email_links,
                ) as rewrite_links, patch(
                    'campaigns.tasks.send_gmail',
                    return_value=f'{name}-message',
                ) as send_email:
                    send_email_step(campaign_lead.id, step.id)

                sent_body = send_email.call_args.args[3]
                if should_rewrite:
                    rewrite_links.assert_called_once()
                    self.assertIn('/api/v1/clicks/track/?t=', sent_body)
                else:
                    rewrite_links.assert_not_called()
                    self.assertIn('href="https://example.test/resource"', sent_body)
                    self.assertNotIn('/api/v1/clicks/track/', sent_body)

    def test_email_webhook_ignores_open_and_click_when_tracking_disabled(self):
        _, open_lead, _ = self._create_tracking_campaign_lead(
            'Open tracking disabled',
            'open-disabled@recipient.test',
            {'track_opens': False},
            channel_type='CONDITION_OPEN',
        )
        _, click_lead, _ = self._create_tracking_campaign_lead(
            'Click tracking disabled',
            'click-disabled@recipient.test',
            {'track_clicks': False},
            channel_type='CONDITION_CLICK',
        )

        with patch('campaigns.tasks._execute_condition_open_step') as open_condition, patch(
            'campaigns.tasks._execute_condition_click_step'
        ) as click_condition:
            open_response = self._post_webhook({
                'event': 'open',
                'email': 'open-disabled@recipient.test',
            })
            click_response = self._post_webhook({
                'event': 'click',
                'email': 'click-disabled@recipient.test',
            })

        self.assertEqual(open_response.status_code, status.HTTP_200_OK)
        self.assertEqual(click_response.status_code, status.HTTP_200_OK)
        open_lead.refresh_from_db()
        click_lead.refresh_from_db()
        self.assertIsNone(open_lead.last_opened_at)
        self.assertIsNone(click_lead.last_clicked_at)
        open_condition.assert_not_called()
        click_condition.assert_not_called()

    def test_email_webhook_records_open_and_click_when_tracking_enabled(self):
        _, open_lead, _ = self._create_tracking_campaign_lead(
            'Open tracking enabled',
            'open-enabled@recipient.test',
            {'track_opens': True},
            channel_type='CONDITION_OPEN',
        )
        _, click_lead, _ = self._create_tracking_campaign_lead(
            'Click tracking enabled webhook',
            'click-enabled@recipient.test',
            {'track_clicks': True},
            channel_type='CONDITION_CLICK',
        )

        with patch('campaigns.tasks._execute_condition_open_step') as open_condition, patch(
            'campaigns.tasks._execute_condition_click_step'
        ) as click_condition:
            open_response = self._post_webhook({
                'event': 'open',
                'email': 'open-enabled@recipient.test',
            })
            click_response = self._post_webhook({
                'event': 'click',
                'email': 'click-enabled@recipient.test',
            })

        self.assertEqual(open_response.status_code, status.HTTP_200_OK)
        self.assertEqual(click_response.status_code, status.HTTP_200_OK)
        open_lead.refresh_from_db()
        click_lead.refresh_from_db()
        self.assertIsNotNone(open_lead.last_opened_at)
        self.assertIsNotNone(click_lead.last_clicked_at)
        open_condition.assert_called_once()
        click_condition.assert_called_once()

    def test_click_tracking_redirect_does_not_record_disabled_clicks(self):
        _, campaign_lead, step = self._create_tracking_campaign_lead(
            'Redirect tracking disabled',
            'redirect-disabled@recipient.test',
            {'track_clicks': False},
            channel_type='CONDITION_CLICK',
        )
        destination = 'https://example.test/landing'
        token = generate_click_token(campaign_lead.id, step.id, destination)

        with patch('campaigns.tasks._execute_condition_click_step') as click_condition:
            response = self.client.get(
                '/api/v1/clicks/track/',
                {'t': token, 'dest': destination},
            )

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(response['Location'], destination)
        campaign_lead.refresh_from_db()
        self.assertIsNone(campaign_lead.last_clicked_at)
        click_condition.assert_not_called()

    def test_click_tracking_redirect_records_click_by_default(self):
        _, campaign_lead, step = self._create_tracking_campaign_lead(
            'Redirect tracking default',
            'redirect-default@recipient.test',
            {},
            channel_type='CONDITION_CLICK',
        )
        destination = 'https://example.test/default'
        token = generate_click_token(campaign_lead.id, step.id, destination)

        with patch('campaigns.tasks._execute_condition_click_step') as click_condition:
            response = self.client.get(
                '/api/v1/clicks/track/',
                {'t': token, 'dest': destination},
            )

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(response['Location'], destination)
        campaign_lead.refresh_from_db()
        self.assertIsNotNone(campaign_lead.last_clicked_at)
        click_condition.assert_called_once()

    def test_tracking_does_not_advance_paused_campaign_or_paused_or_unsubscribed_lead(self):
        from campaigns.utils import generate_open_token

        cases = (
            ('paused_campaign', 'PAUSED', 'ACTIVE', False),
            ('paused_lead', 'ACTIVE', 'PAUSED', False),
            ('unsubscribed_lead', 'ACTIVE', 'ACTIVE', True),
        )
        for label, camp_status, clead_status, unsub in cases:
            with self.subTest(case=label):
                campaign_c, click_cl, click_step = self._create_tracking_campaign_lead(
                    f'Click {label}',
                    f'click-{label}@recipient.test',
                    {'track_clicks': True},
                    channel_type='CONDITION_CLICK',
                )
                campaign_o, open_cl, open_step = self._create_tracking_campaign_lead(
                    f'Open {label}',
                    f'open-{label}@recipient.test',
                    {'track_opens': True},
                    channel_type='CONDITION_OPEN',
                )
                for camp, cl in ((campaign_c, click_cl), (campaign_o, open_cl)):
                    camp.status = camp_status
                    camp.save(update_fields=['status'])
                    cl.status = clead_status
                    cl.save(update_fields=['status'])
                    if unsub:
                        cl.lead.global_unsubscribe = True
                        cl.lead.save(update_fields=['global_unsubscribe'])

                dest = f'https://example.test/{label}'
                click_token = generate_click_token(click_cl.id, click_step.id, dest)
                open_token = generate_open_token(open_cl.id, open_step.id)

                with patch('campaigns.tasks._execute_condition_click_step') as click_cond, patch(
                    'campaigns.tasks._execute_condition_open_step'
                ) as open_cond:
                    r_click = self.client.get('/api/v1/clicks/track/', {'t': click_token, 'dest': dest})
                    r_open = self.client.get('/api/v1/opens/track/', {'t': open_token})
                    r_wh_click = self._post_webhook({'event': 'click', 'email': f'click-{label}@recipient.test'})
                    r_wh_open = self._post_webhook({'event': 'open', 'email': f'open-{label}@recipient.test'})

                self.assertEqual(r_click.status_code, status.HTTP_302_FOUND)
                self.assertEqual(r_click['Location'], dest)
                self.assertEqual(r_open.status_code, status.HTTP_200_OK)
                self.assertEqual(r_wh_click.status_code, status.HTTP_200_OK)
                self.assertEqual(r_wh_open.status_code, status.HTTP_200_OK)
                click_cond.assert_not_called()
                open_cond.assert_not_called()
                click_cl.refresh_from_db()
                open_cl.refresh_from_db()
                self.assertEqual(click_cl.status, clead_status)
                self.assertEqual(open_cl.status, clead_status)
                self.assertEqual(click_cl.current_step_id, click_step.id)
                self.assertEqual(open_cl.current_step_id, open_step.id)

    def _make_campaign(self, status='ACTIVE', last_sent_days_ago=None, created_days_ago=0):
        campaign = Campaign.objects.create(
            organization=self.organization, name='Stale check', status=status,
        )
        updates = {'created_at': timezone.now() - timedelta(days=created_days_ago)}
        if last_sent_days_ago is not None:
            updates['last_sent_at'] = timezone.now() - timedelta(days=last_sent_days_ago)
        Campaign.objects.filter(id=campaign.id).update(**updates)
        return campaign

    def _is_stale(self, campaign):
        response = self.client.get(f'/api/v1/campaigns/{campaign.id}/')
        self.assertEqual(response.status_code, 200)
        return response.data['is_stale']

    def test_active_campaign_with_no_send_for_over_14_days_is_stale(self):
        campaign = self._make_campaign(last_sent_days_ago=15, created_days_ago=30)
        self.assertTrue(self._is_stale(campaign))

    def test_active_campaign_that_sent_recently_is_not_stale(self):
        campaign = self._make_campaign(last_sent_days_ago=2, created_days_ago=30)
        self.assertFalse(self._is_stale(campaign))

    def test_new_active_campaign_that_has_not_sent_yet_is_not_stale(self):
        self.assertFalse(self._is_stale(self._make_campaign()))

    def test_old_active_campaign_that_never_sent_is_stale(self):
        self.assertTrue(self._is_stale(self._make_campaign(created_days_ago=20)))

    def test_paused_campaign_is_never_stale(self):
        campaign = self._make_campaign(status='PAUSED', last_sent_days_ago=40, created_days_ago=60)
        self.assertFalse(self._is_stale(campaign))


    def test_duplicate_campaign_copies_settings_steps_but_not_leads_or_counters(self):
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization, connected_by=self.user,
            email_address='duplicate-sender@acme.test', provider='GOOGLE',
        )
        source = Campaign.objects.create(
            organization=self.organization, name='Outreach', status='ACTIVE',
            connected_account=account,
            settings={'timezone': 'UTC', 'steps': [{'type': 'EMAIL', 'subject': 'Hello'}]},
            leads_count=5, sent_count=4, open_count=3, reply_count=2,
            clicked_count=1, bounced_count=1, last_sent_at=timezone.now(),
        )
        originals = [
            SequenceStep.objects.create(
                organization=self.organization, campaign=source,
                step_order=order, channel_type=channel,
                delay_minutes=delay, template_subject=subject, template_body=body,
            )
            for order, channel, delay, subject, body in [
                (1, 'EMAIL', 0, 'Welcome', 'Hello {{firstName}}'),
                (2, 'WAIT', 1440, '', ''),
            ]
        ]
        response = self.client.post(f'/api/v1/campaigns/{source.id}/duplicate/')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        copied = Campaign.objects.get(pk=response.data['id'])
        self.assertNotEqual(copied.id, source.id)
        self.assertEqual(copied.organization_id, self.organization.id)
        self.assertEqual(copied.name, 'Outreach (Copy)')
        self.assertEqual(copied.status, 'DRAFT')
        self.assertEqual(copied.settings, source.settings)
        self.assertEqual(copied.connected_account_id, account.id)
        self.assertIsNone(copied.last_sent_at)
        for field in ('leads_count', 'sent_count', 'open_count', 'reply_count', 'clicked_count', 'bounced_count'):
            self.assertEqual(getattr(copied, field), 0, field)
        self.assertFalse(copied.enrolled_leads.exists())
        steps = list(copied.steps.order_by('step_order'))
        self.assertEqual(len(steps), len(originals))
        self.assertEqual(
            [(s.step_order, s.channel_type, s.delay_minutes, s.template_subject, s.template_body) for s in steps],
            [(s.step_order, s.channel_type, s.delay_minutes, s.template_subject, s.template_body) for s in originals],
        )
        self.assertTrue(all(step.id != original.id for step, original in zip(steps, originals)))
        self.assertEqual(len(response.data['steps']), 2)
        source.refresh_from_db()
        self.assertEqual(source.status, 'ACTIVE')
        self.assertEqual(source.leads_count, 5)

    def test_duplicate_requires_replacement_for_lost_sender(self):
        teammate = User.objects.create_user(email='sender@acme.test', organization=self.organization)
        sender = ConnectedEmailAccount.objects.create(
            organization=self.organization, connected_by=teammate, email_address=teammate.email,
        )
        source = Campaign.objects.create(
            organization=self.organization, name='Outreach', connected_account=sender,
        )
        SequenceStep.objects.create(
            organization=self.organization, campaign=source, step_order=1, channel_type='EMAIL',
        )
        for scenario in ('unowned', 'deleted'):
            with self.subTest(sender=scenario):
                if scenario == 'deleted':
                    sender.delete()
                response = self.client.post(f'/api/v1/campaigns/{source.pk}/duplicate/')
                self.assertEqual(response.status_code, 201, response.data)
                copy = Campaign.objects.get(pk=response.data['id'])
                self.assertIsNone(copy.connected_account_id)
                self.assertTrue(copy.sender_disconnected)
                lead = Lead.objects.create(organization=self.organization, email=f'{scenario}@example.com')
                CampaignLead.objects.create(organization=self.organization, campaign=copy, lead=lead)
                result = self.client.post(f'/api/v1/campaigns/{copy.pk}/launch/')
                self.assertEqual(result.status_code, 400, result.data)
                self.assertIn('Select a valid sender account for this campaign', result.data['error'])
                copy.refresh_from_db()
                self.assertEqual(copy.status, 'DRAFT')

    def test_duplicate_campaign_with_no_steps_and_max_length_name(self):
        name = 'A' * 255
        original = Campaign.objects.create(organization=self.organization, name=name)
        response = self.client.post(f'/api/v1/campaigns/{original.id}/duplicate/')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        copied = Campaign.objects.get(pk=response.data['id'])
        self.assertEqual(copied.name, 'A' * 248 + ' (Copy)')
        self.assertFalse(copied.sender_disconnected)
        self.assertFalse(copied.steps.exists())
        self.assertEqual(copied.status, 'DRAFT')

    def test_duplicate_campaign_remaps_settings_step_ids_for_updates(self):
        source = Campaign.objects.create(
            organization=self.organization,
            name='Remapped sequence',
            settings={'timezone': 'UTC'},
        )
        originals = [
            SequenceStep.objects.create(
                organization=self.organization,
                campaign=source,
                step_order=order,
                channel_type=channel,
                delay_minutes=delay,
                template_subject=subject,
                template_body=body,
            )
            for order, channel, delay, subject, body in [
                (1, 'EMAIL', 0, 'Welcome', 'Hello'),
                (2, 'WAIT', 1440, '', ''),
            ]
        ]
        source_settings = {
            'timezone': 'UTC',
            'steps': [
                {'id': str(originals[0].id), 'type': 'EMAIL', 'subject': 'Welcome', 'custom': 'keep'},
                {'id': str(originals[1].id), 'type': 'WAIT', 'delay_value': 1, 'custom': 'also keep'},
            ],
        }
        source.settings = source_settings
        source.save(update_fields=['settings'])
        original_step_values = list(
            source.steps.order_by('step_order').values_list(
                'id', 'step_order', 'channel_type', 'delay_minutes', 'template_subject', 'template_body',
            )
        )

        duplicate_response = self.client.post(f'/api/v1/campaigns/{source.id}/duplicate/')
        self.assertEqual(duplicate_response.status_code, status.HTTP_201_CREATED, duplicate_response.data)
        duplicate_id = duplicate_response.data['id']
        serialized_step_ids = [step['id'] for step in duplicate_response.data['steps']]
        settings_step_ids = [step['id'] for step in duplicate_response.data['settings']['steps']]
        self.assertEqual(settings_step_ids, serialized_step_ids)
        self.assertEqual(
            settings_step_ids,
            [
                str(step_id)
                for step_id in Campaign.objects.get(pk=duplicate_id).steps.order_by(
                    'step_order',
                ).values_list('id', flat=True)
            ],
        )
        self.assertEqual(
            [step['custom'] for step in duplicate_response.data['settings']['steps']],
            ['keep', 'also keep'],
        )

        update_response = self.client.patch(
            f'/api/v1/campaigns/{duplicate_id}/',
            {'settings': duplicate_response.data['settings']},
            format='json',
        )
        self.assertEqual(update_response.status_code, status.HTTP_200_OK, update_response.data)
        self.assertEqual(
            [step['id'] for step in update_response.data['settings']['steps']],
            [step['id'] for step in update_response.data['steps']],
        )

        source.refresh_from_db()
        self.assertEqual(source.settings, source_settings)
        self.assertEqual(
            list(
                source.steps.order_by('step_order').values_list(
                    'id', 'step_order', 'channel_type', 'delay_minutes', 'template_subject', 'template_body',
                )
            ),
            original_step_values,
        )

    def test_duplicate_campaign_leaves_malformed_settings_steps_unchanged(self):
        malformed_settings = (
            ['not', 'an', 'object'],
            {'steps': {'id': 'not-a-list'}},
            {'steps': [None, 'not-an-object', {'id': 'not-a-uuid'}]},
        )
        for index, settings in enumerate(malformed_settings):
            with self.subTest(settings=settings):
                source = Campaign.objects.create(
                    organization=self.organization,
                    name=f'Malformed settings {index}',
                    settings=settings,
                )
                response = self.client.post(f'/api/v1/campaigns/{source.id}/duplicate/')
                self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
                self.assertEqual(response.data['settings'], settings)

    def test_duplicate_requires_manager_permission_and_post(self):
        original = Campaign.objects.create(organization=self.organization, name='Restricted')
        url = f'/api/v1/campaigns/{original.id}/duplicate/'
        self.assertEqual(self.client.get(url).status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.user.role = 'MEMBER'
        self.user.save(update_fields=['role'])
        self.assertEqual(self.client.post(url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(Campaign.objects.filter(organization=self.organization).count(), 1)
        self.client.force_authenticate(user=None)
        self.assertIn(self.client.post(url).status_code, (401, 403))

    def test_duplicate_cannot_access_another_organization(self):
        other_org = Organization.objects.create(name='Other org')
        other = Campaign.objects.create(organization=other_org, name='Private')
        response = self.client.post(f'/api/v1/campaigns/{other.id}/duplicate/')
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(Campaign.objects.filter(organization=self.organization).count(), 0)

    def test_duplicate_rolls_back_when_copying_steps_fails(self):
        original = Campaign.objects.create(organization=self.organization, name='Atomic')
        SequenceStep.objects.create(
            organization=self.organization, campaign=original,
            step_order=1, channel_type='EMAIL', template_body='Hello',
        )
        with patch('campaigns.views.SequenceStep.objects.bulk_create', side_effect=RuntimeError('simulated failure')):
            with self.assertRaises(RuntimeError):
                self.client.post(f'/api/v1/campaigns/{original.id}/duplicate/')
        self.assertEqual(Campaign.objects.filter(organization=self.organization).count(), 1)

    def test_create_campaign_syncs_sequence_steps_from_builder_payload(self):
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )

        payload = {
            'name': 'Onboarding',
            'status': 'ACTIVE',
            'settings': {
                'timezone': 'UTC',
                'steps': [
                    {'type': 'EMAIL', 'subject': 'Hello {{firstName}}', 'body': 'Hi {{firstName}}'},
                    {'type': 'WAIT', 'delay_value': 2, 'delay_unit': 'days'},
                ],
            },
            'connected_account_id': str(account.id),
        }

        response = self.client.post('/api/v1/campaigns/', payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        campaign = Campaign.objects.get(id=response.data['id'])
        self.assertEqual(campaign.connected_account_id, account.id)

        steps = list(campaign.steps.order_by('step_order'))
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[0].channel_type, 'EMAIL')
        self.assertEqual(steps[0].template_subject, 'Hello {{firstName}}')
        self.assertEqual(steps[1].channel_type, 'WAIT')
        self.assertEqual(steps[1].delay_minutes, 2880)

    def test_create_custom_connected_account_from_settings(self):
        payload = {
            'email_address': 'custom-sender@acme.test',
            'smtp_host': 'smtp.acme.test',
            'smtp_port': 587,
            'smtp_username': 'smtp-user',
            'smtp_password': 'smtp-pass',
            'smtp_use_tls': True,
            'smtp_use_ssl': False,
            'imap_host': 'imap.acme.test',
            'imap_port': 993,
            'imap_username': 'imap-user',
            'imap_password': 'imap-pass',
            'imap_use_ssl': True,
        }

        response = self.client.post('/api/v1/connected-accounts/', payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['provider'], 'CUSTOM')
        self.assertTrue(response.data['supports_smtp'])
        self.assertTrue(response.data['supports_imap'])

        account = ConnectedEmailAccount.objects.get(email_address='custom-sender@acme.test')
        self.assertEqual(account.provider, 'CUSTOM')
        self.assertEqual(account.smtp_host, 'smtp.acme.test')
        self.assertEqual(account.imap_host, 'imap.acme.test')
        self.assertEqual(account.connected_by, self.user)
        self.assertTrue(account.warmup_enabled)
        self.assertEqual(account.warmup_start_date, timezone.now().date())
        self.assertEqual(account.warmup_day, 1)
        self.assertEqual(account.daily_send_limit, 10)

        ConnectedEmailAccount.objects.filter(pk=account.pk).update(warmup_day=2, daily_send_limit=15)
        response = self.client.post('/api/v1/connected-accounts/', payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        account.refresh_from_db()
        self.assertEqual(account.warmup_day, 2)
        self.assertEqual(account.daily_send_limit, 15)

    def test_create_custom_connected_account_matches_email_case_insensitively(self):
        payload = {
            'email_address': 'Case-Sender@acme.test',
            'smtp_host': 'smtp.acme.test',
            'smtp_port': 587,
            'smtp_username': 'smtp-user',
            'smtp_password': 'smtp-pass',
            'smtp_use_tls': True,
            'smtp_use_ssl': False,
            'imap_host': 'imap.acme.test',
            'imap_port': 993,
            'imap_username': 'imap-user',
            'imap_password': 'imap-pass',
            'imap_use_ssl': True,
        }

        response = self.client.post('/api/v1/connected-accounts/', payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        account = ConnectedEmailAccount.objects.get(email_address__iexact='case-sender@acme.test')
        ConnectedEmailAccount.objects.filter(pk=account.pk).update(warmup_day=4, daily_send_limit=40)

        payload['email_address'] = 'case-sender@acme.test'
        payload['smtp_host'] = 'smtp2.acme.test'
        response = self.client.post('/api/v1/connected-accounts/', payload, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            ConnectedEmailAccount.objects.filter(email_address__iexact='case-sender@acme.test').count(),
            1,
        )
        account.refresh_from_db()
        self.assertEqual(account.smtp_host, 'smtp2.acme.test')
        self.assertEqual(account.warmup_day, 4)
        self.assertEqual(account.daily_send_limit, 40)

    def test_create_custom_connected_account_requires_secure_smtp_transport(self):
        payload = {
            'email_address': 'insecure-sender@acme.test',
            'smtp_host': 'smtp.acme.test',
            'smtp_port': 25,
            'smtp_username': 'smtp-user',
            'smtp_password': 'smtp-pass',
            'smtp_use_tls': False,
            'smtp_use_ssl': False,
            'imap_host': 'imap.acme.test',
            'imap_port': 993,
            'imap_username': 'imap-user',
            'imap_password': 'imap-pass',
            'imap_use_ssl': True,
        }

        response = self.client.post('/api/v1/connected-accounts/', payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('smtp_use_tls', response.data)

    def test_custom_connected_account_passwords_are_encrypted_at_rest(self):
        payload = {
            'email_address': 'encrypted-sender@acme.test',
            'smtp_host': 'smtp.acme.test',
            'smtp_port': 587,
            'smtp_username': 'smtp-user',
            'smtp_password': 'smtp-pass',
            'smtp_use_tls': True,
            'smtp_use_ssl': False,
            'imap_host': 'imap.acme.test',
            'imap_port': 993,
            'imap_username': 'imap-user',
            'imap_password': 'imap-pass',
            'imap_use_ssl': True,
        }

        response = self.client.post('/api/v1/connected-accounts/', payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        account = ConnectedEmailAccount.objects.get(email_address='encrypted-sender@acme.test')
        self.assertEqual(account.smtp_password, 'smtp-pass')
        self.assertEqual(account.imap_password, 'imap-pass')

        with connection.cursor() as cursor:
            param = account.id.hex if connection.vendor == 'sqlite' else str(account.id)
            cursor.execute(
                "SELECT smtp_password, imap_password FROM campaigns_connectedemailaccount WHERE id = %s",
                [param],
            )
            stored_smtp_password, stored_imap_password = cursor.fetchone()

        self.assertNotEqual(stored_smtp_password, 'smtp-pass')
        self.assertNotEqual(stored_imap_password, 'imap-pass')
        self.assertTrue(stored_smtp_password.startswith('enc::'))
        self.assertTrue(stored_imap_password.startswith('enc::'))

    def test_encrypt_mailbox_credential_encrypts_plaintext_with_prefix(self):
        raw_password = 'enc::not-actually-encrypted'
        encrypted_password = encrypt_mailbox_credential(raw_password)

        self.assertNotEqual(encrypted_password, raw_password)
        self.assertTrue(encrypted_password.startswith('enc::'))
        self.assertEqual(decrypt_mailbox_credential(encrypted_password), raw_password)

    @override_settings(DEBUG=False, MAILBOX_CREDENTIALS_ENCRYPTION_KEY='')
    def test_encrypt_mailbox_credential_requires_dedicated_key_outside_debug(self):
        with self.assertRaises(ImproperlyConfigured):
            encrypt_mailbox_credential('smtp-pass')

    def test_create_campaign_supports_all_step_and_condition_types(self):
        payload = {
            'name': 'All step types',
            'status': 'DRAFT',
            'settings': {
                'steps': [
                    {'type': 'EMAIL', 'subject': 'Email subject', 'body': 'Email body'},
                    {'type': 'SMS', 'body': 'SMS body', 'delay_value': 5, 'delay_unit': 'minutes'},
                    {'type': 'WHATSAPP', 'body': 'WhatsApp body', 'delay_value': 2, 'delay_unit': 'hours'},
                    {'type': 'LINKEDIN', 'description': 'Send LinkedIn connection'},
                    {'type': 'WAIT', 'delay_value': 1, 'delay_unit': 'days'},
                    {'type': 'MANUAL', 'description': 'Review lead manually'},
                    {'type': 'CONDITION_OPEN', 'condition_time': '3 days'},
                    {'type': 'CONDITION_REPLY', 'condition_time': '1 week'},
                    {'type': 'CONDITION_CLICK', 'condition_time': 'not-a-valid-value'},
                ],
            },
        }

        response = self.client.post('/api/v1/campaigns/', payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        campaign = Campaign.objects.get(id=response.data['id'])
        steps = list(campaign.steps.order_by('step_order'))
        self.assertEqual(len(steps), 9)

        expected = [
            ('EMAIL', 0, 'Email subject', 'Email body'),
            ('SMS', 5, '', 'SMS body'),
            ('WHATSAPP', 120, '', 'WhatsApp body'),
            ('LINKEDIN', 0, '', 'Send LinkedIn connection'),
            ('WAIT', 1440, '', ''),
            ('MANUAL', 0, '', 'Review lead manually'),
            ('CONDITION_OPEN', 4320, '', ''),
            ('CONDITION_REPLY', 10080, '', ''),
            ('CONDITION_CLICK', 1440, '', ''),
        ]
        for index, (channel_type, delay_minutes, subject, body) in enumerate(expected):
            with self.subTest(step_order=index + 1, channel_type=channel_type):
                self.assertEqual(steps[index].channel_type, channel_type)
                self.assertEqual(steps[index].delay_minutes, delay_minutes)
                self.assertEqual(steps[index].template_subject or '', subject)
                self.assertEqual(steps[index].template_body or '', body)

    def test_personalize_email_replaces_custom_variables(self):
        lead = Lead.objects.create(
            organization=self.organization,
            email='custom-vars@acme.test',
            first_name='Casey',
            custom_variables={
                'industry': 'SaaS',
                'meeting_time': '10:30 AM',
            },
        )

        subject, body = personalize_email(
            'Hello {{firstName}} from {{industry}}',
            'Can we talk at {{meeting_time}}?',
            lead,
        )

        self.assertEqual(subject, 'Hello Casey from SaaS')
        self.assertEqual(body, 'Can we talk at 10:30 AM?')

    @override_settings(AI_PROVIDER='ollama', OLLAMA_BASE_URL='http://ollama.test:11434', OLLAMA_MODEL='test-model')
    def test_personalize_email_uses_ollama_provider(self):
        lead = Lead.objects.create(organization=self.organization, email='ollama@acme.test',
                                   first_name='Casey', company='Acme')
        ollama_reply = {'message': {'content': '{"subject": "Idea for Acme", "body": "Hi {{firstName}}, tailored."}'}}

        with patch('campaigns.ai.requests.post') as post:
            post.return_value.json.return_value = ollama_reply
            subject, body = personalize_email('Hello {{firstName}}', 'Generic body', lead)

        self.assertEqual(subject, 'Idea for Acme')
        self.assertEqual(body, 'Hi Casey, tailored.')
        self.assertEqual(post.call_args.args[0], 'http://ollama.test:11434/api/chat')
        self.assertEqual(post.call_args.kwargs['json']['model'], 'test-model')

    @override_settings(AI_PROVIDER='ollama', OLLAMA_BASE_URL='http://ollama.test:11434')
    def test_personalize_email_rejects_placeholders_and_falls_back(self):
        lead = Lead.objects.create(organization=self.organization, email='guard@acme.test', first_name='Casey')
        bad = {'message': {'content': '{"subject": "Hi", "body": "Hi Casey, from [Your Company Name]\\nBest,\\nKuldeep"}'}}

        with patch('campaigns.ai.requests.post') as post:
            post.return_value.json.return_value = bad
            subject, body = personalize_email('Hello {{firstName}}', 'Body\nBest,\nKuldeep', lead)

        self.assertEqual(post.call_count, 2)  # one retry
        self.assertEqual((subject, body), ('Hello Casey', 'Body\nBest,\nKuldeep'))

    @override_settings(AI_PROVIDER='ollama', OLLAMA_BASE_URL='http://ollama.test:11434')
    def test_personalize_email_rejects_lost_sign_off(self):
        lead = Lead.objects.create(organization=self.organization, email='signoff@acme.test', first_name='Casey')
        bad = {'message': {'content': '{"subject": "Hi", "body": "Hi Casey, tailored text."}'}}

        with patch('campaigns.ai.requests.post') as post:
            post.return_value.json.return_value = bad
            _, body = personalize_email('Hello', 'Body\nBest,\nKuldeep', lead)

        self.assertEqual(body, 'Body\nBest,\nKuldeep')

    @override_settings(AI_PROVIDER='ollama', OLLAMA_BASE_URL='http://ollama.test:11434')
    def test_personalize_email_converts_bracket_placeholders_to_merge_tags(self):
        lead = Lead.objects.create(organization=self.organization, email='brackets@acme.test',
                                   first_name='Casey', company='Acme')
        reply = {'message': {'content': '{"subject": "Idea for [Company]", "body": "Hi [FirstName],\\nBest,\\nKuldeep"}'}}

        with patch('campaigns.ai.requests.post') as post:
            post.return_value.json.return_value = reply
            subject, body = personalize_email('Hello', 'Body\nBest,\nKuldeep', lead)

        self.assertEqual(subject, 'Idea for Acme')
        self.assertEqual(body, 'Hi Casey,\nBest,\nKuldeep')

    @override_settings(AI_PROVIDER='ollama', OLLAMA_BASE_URL='http://ollama.test:11434')
    def test_personalize_email_falls_back_when_ollama_is_down(self):
        lead = Lead.objects.create(organization=self.organization, email='down@acme.test', first_name='Casey')

        with patch('campaigns.ai.requests.post', side_effect=ConnectionError('refused')):
            subject, body = personalize_email('Hello {{firstName}}', 'Body for {{firstName}}', lead)

        self.assertEqual((subject, body), ('Hello Casey', 'Body for Casey'))

    @override_settings(AI_PROVIDER='ollama', OLLAMA_BASE_URL='http://ollama.test:11434')
    def test_personalize_email_respects_org_ai_toggle(self):
        self.organization.enable_ai_personalization = False
        self.organization.save()
        lead = Lead.objects.create(organization=self.organization, email='off@acme.test', first_name='Casey')

        with patch('campaigns.ai.requests.post') as post:
            subject, _ = personalize_email('Hello {{firstName}}', 'Body', lead)

        post.assert_not_called()
        self.assertEqual(subject, 'Hello Casey')

    def _mock_gemini_response(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {
            'candidates': [{'content': {'parts': [{
                'text': '{"subject": "Tailored subject", "body": "Personalized body"}',
            }]}}],
        }
        return response

    def test_personalize_email_uses_org_gemini_key_without_global_key(self):
        self.organization.gemini_api_key = 'organization-gemini-key'
        self.organization.save(update_fields=['gemini_api_key'])
        lead = Lead.objects.create(organization=self.organization, email='org-key@acme.test')

        response = self._mock_gemini_response()
        with self.settings(AI_PROVIDER='none', GEMINI_API_KEY=''):
            with patch('campaigns.gemini.requests.post', return_value=response) as post:
                subject, body = personalize_email('Generic subject', 'Generic body', lead)

        self.assertEqual((subject, body), ('Tailored subject', 'Personalized body'))
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs['headers']['x-goog-api-key'], 'organization-gemini-key')
        self.assertEqual(post.call_args.kwargs['timeout'], (5, 60))

    def test_personalize_email_prefers_org_gemini_key_over_global_key(self):
        self.organization.gemini_api_key = 'organization-gemini-key'
        self.organization.save(update_fields=['gemini_api_key'])
        lead = Lead.objects.create(organization=self.organization, email='org-override@acme.test')

        response = self._mock_gemini_response()
        with self.settings(AI_PROVIDER='gemini', GEMINI_API_KEY='global-gemini-key'):
            with patch('campaigns.gemini.requests.post', return_value=response) as post:
                subject, body = personalize_email('Generic subject', 'Generic body', lead)

        self.assertEqual((subject, body), ('Tailored subject', 'Personalized body'))
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs['headers']['x-goog-api-key'], 'organization-gemini-key')
        self.assertEqual(post.call_args.kwargs['timeout'], (5, 60))

    def test_personalize_email_respects_disabled_org_toggle_with_global_gemini(self):
        self.organization.gemini_api_key = 'organization-gemini-key'
        self.organization.enable_ai_personalization = False
        self.organization.save(update_fields=['gemini_api_key', 'enable_ai_personalization'])
        lead = Lead.objects.create(organization=self.organization, email='disabled-ai@acme.test')

        response = self._mock_gemini_response()
        with self.settings(AI_PROVIDER='gemini', GEMINI_API_KEY='global-gemini-key'):
            with patch('campaigns.gemini.requests.post', return_value=response) as post:
                subject, body = personalize_email('Generic subject', 'Generic body', lead)

        self.assertEqual((subject, body), ('Generic subject', 'Generic body'))
        post.assert_not_called()

    def test_process_active_leads_advances_all_non_email_step_types(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='All non-email step flow',
            status='ACTIVE',
        )
        sms_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='SMS',
            delay_minutes=0,
            template_body='SMS',
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='WHATSAPP',
            delay_minutes=0,
            template_body='WhatsApp',
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=3,
            channel_type='LINKEDIN',
            delay_minutes=0,
            template_body='LinkedIn',
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=4,
            channel_type='WAIT',
            delay_minutes=0,
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=5,
            channel_type='MANUAL',
            delay_minutes=0,
            template_body='Manual task',
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=6,
            channel_type='CONDITION_OPEN',
            delay_minutes=0,
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=7,
            channel_type='CONDITION_CLICK',
            delay_minutes=0,
        )
        email_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=8,
            channel_type='EMAIL',
            delay_minutes=5,
            template_subject='Final step',
            template_body='Email',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='all-types@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=sms_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
            last_opened_at=timezone.now(),
            last_clicked_at=timezone.now(),
        )

        now = timezone.now()
        with patch('campaigns.tasks.send_email_step.delay') as mocked_delay:
            processed = process_active_leads_once(now=now)

        self.assertEqual(processed, 1)
        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.current_step_id, email_step.id)
        self.assertEqual(campaign_lead.status, 'ACTIVE')
        self.assertGreaterEqual(campaign_lead.next_execution_time, now + timedelta(minutes=5))
        mocked_delay.assert_not_called()

    def test_sms_and_call_steps_are_reminders_for_leads_with_phone(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='SMS and call reminders',
            status='ACTIVE',
        )
        call_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='CALL',
            delay_minutes=0,
            template_body='Call {{first_name}}',
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='SMS',
            delay_minutes=0,
            template_body='Hi {{first_name}}',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='phone@acme.test',
            first_name='Pat',
            phone='+15550100',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=call_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
        )

        process_active_leads_once(now=timezone.now())

        campaign_lead.refresh_from_db()
        campaign.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'FINISHED')
        self.assertIsNone(campaign_lead.current_step_id)
        self.assertEqual(campaign.status, 'COMPLETED')

    def test_launch_processing_uses_fresh_steps_after_sequence_resync(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Fresh step cache flow',
            status='ACTIVE',
            settings={'steps': [{'type': 'WAIT'}]},
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Old',
            template_body='Old',
        )

        # Warm step lookup first, then resync sequence to mimic builder save flow.
        _get_campaign_steps(campaign)
        SequenceStep.objects.filter(campaign=campaign).delete()
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='WAIT',
            delay_minutes=0,
        )

        lead = Lead.objects.create(
            organization=self.organization,
            email='fresh-steps@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            status='ENROLLED',
        )

        processed = process_active_leads_once(now=timezone.now())
        self.assertEqual(processed, 1)

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'FINISHED')
        self.assertIsNone(campaign_lead.current_step)

    def test_process_active_leads_advances_non_email_steps(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Non-email flow',
            status='ACTIVE',
        )
        wait_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='WAIT',
            delay_minutes=0,
        )
        email_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='EMAIL',
            delay_minutes=30,
            template_subject='Hello',
            template_body='Hi there',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='lead@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=wait_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
        )

        process_active_leads()
        campaign_lead.refresh_from_db()

        self.assertEqual(campaign_lead.current_step_id, email_step.id)
        self.assertEqual(campaign_lead.status, 'ACTIVE')
        self.assertGreaterEqual(campaign_lead.next_execution_time, timezone.now() + timedelta(minutes=29))

    def test_delayed_wait_step_progresses_to_next_email_when_due(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Email wait email',
            status='ACTIVE',
        )
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='delay-sender@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign.connected_account = account
        campaign.save(update_fields=['connected_account'])
        first_email = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='First',
            template_body='First body',
        )
        wait_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='WAIT',
            delay_minutes=2,
        )
        second_email = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=3,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Second',
            template_body='Second body',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='delay-flow@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=first_email,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(seconds=1),
        )

        with patch('campaigns.tasks.send_email_step.delay', side_effect=lambda cid, sid: send_email_step(cid, sid)):
            with patch('campaigns.tasks.send_gmail', side_effect=['msg-1', 'msg-2']):
                now = timezone.now()
                process_active_leads_once(now=now)
                campaign_lead.refresh_from_db()
                self.assertEqual(campaign_lead.current_step_id, wait_step.id)
                self.assertEqual(campaign_lead.status, 'ACTIVE')
                self.assertEqual(campaign_lead.last_sent_message_id, 'msg-1')

                process_active_leads_once(now=now + timedelta(minutes=1))
                campaign_lead.refresh_from_db()
                self.assertEqual(campaign_lead.current_step_id, wait_step.id)
                self.assertEqual(campaign_lead.last_sent_message_id, 'msg-1')

                future_now = now + timedelta(minutes=2, seconds=1)
                with patch('campaigns.tasks.timezone.now', return_value=future_now):
                    process_active_leads_once(now=future_now)
                    campaign_lead.refresh_from_db()
                    if campaign_lead.status != 'FINISHED':
                        self.assertEqual(campaign_lead.current_step_id, second_email.id)
                        process_active_leads_once(now=future_now)
                        campaign_lead.refresh_from_db()
                self.assertEqual(campaign_lead.status, 'FINISHED')
                self.assertEqual(campaign_lead.last_sent_message_id, 'msg-2')

    def test_campaign_auto_completes_when_all_enrolled_leads_finish(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Auto-complete flow',
            status='ACTIVE',
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='MANUAL',
            delay_minutes=0,
            template_body='Do a manual task',
        )

        lead_one = Lead.objects.create(
            organization=self.organization,
            email='auto1@acme.test',
        )
        lead_two = Lead.objects.create(
            organization=self.organization,
            email='auto2@acme.test',
        )
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead_one,
            status='ENROLLED',
        )
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead_two,
            status='ENROLLED',
        )

        processed = process_active_leads_once(now=timezone.now())
        self.assertEqual(processed, 2)

        campaign.refresh_from_db()
        self.assertEqual(campaign.status, 'COMPLETED')
        self.assertFalse(
            CampaignLead.objects.filter(campaign=campaign).exclude(status='FINISHED').exists()
        )

    def test_process_active_leads_queues_email_steps(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Email flow',
            status='ACTIVE',
        )
        email_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='Hi there',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='lead2@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=email_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
        )

        with patch('campaigns.tasks.send_email_step.delay') as mocked_delay:
            process_active_leads()
            mocked_delay.assert_called_once_with(str(campaign_lead.id), str(email_step.id))

    def test_create_campaign_rejects_connected_account_not_owned_by_current_user(self):
        teammate = User.objects.create_user(
            email='teammate@acme.test',
            password='StrongPass123!',
            organization=self.organization,
            role='USER',
        )
        teammate_account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=teammate,
            email_address='teammate@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )

        payload = {
            'name': 'Unauthorized sender',
            'status': 'DRAFT',
            'settings': {'steps': []},
            'connected_account_id': str(teammate_account.id),
        }
        response = self.client.post('/api/v1/campaigns/', payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('connected_account_id', response.data)

    def test_connected_accounts_endpoint_returns_only_current_user_accounts(self):
        self.user.role = User.ROLE_MEMBER
        self.user.save(update_fields=['role'])
        teammate = User.objects.create_user(
            email='teammate2@acme.test',
            password='StrongPass123!',
            organization=self.organization,
            role='USER',
        )
        mine = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='owner@acme.test',
            provider='GOOGLE',
            access_token='token1',
            refresh_token='refresh1',
        )
        ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=teammate,
            email_address='teammate2@acme.test',
            provider='GOOGLE',
            access_token='token2',
            refresh_token='refresh2',
        )

        response = self.client.get('/api/v1/connected-accounts/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]['id'], str(mine.id))

    def test_send_email_step_does_not_advance_when_gmail_send_fails(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Send failure flow',
            status='ACTIVE',
        )
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign.connected_account = account
        campaign.save(update_fields=['connected_account'])

        email_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='Hi there',
        )
        second_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='WAIT',
            delay_minutes=10,
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='lead3@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=email_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
        )

        with patch('campaigns.tasks.send_gmail', side_effect=Exception('gmail disabled')):
            send_email_step(campaign_lead.id, email_step.id)

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.current_step_id, email_step.id)
        self.assertNotEqual(campaign_lead.current_step_id, second_step.id)
        self.assertEqual(campaign_lead.status, 'ACTIVE')
        self.assertIsNone(campaign_lead.last_sent_message_id)
        self.assertGreater(campaign_lead.next_execution_time, timezone.now())

    def test_condition_reply_step_stops_sequence_when_reply_detected(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Condition reply flow',
            status='ACTIVE',
        )
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender-condition@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign.connected_account = account
        campaign.save(update_fields=['connected_account'])

        condition_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='CONDITION_REPLY',
            delay_minutes=0,
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Should not send',
            template_body='x',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='condition-lead@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=condition_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
            last_sent_message_id='mid-123',
        )

        with patch('campaigns.tasks.check_for_replies', return_value={'mid-123': 'thanks'}):
            process_active_leads_once(now=timezone.now())

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'REPLIED')
        self.assertIsNone(campaign_lead.current_step)
        self.assertIsNone(campaign_lead.next_execution_time)

    def test_condition_reply_routes_to_yes_branch_when_configured(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Condition reply yes branch',
            status='ACTIVE',
            settings={
                'stop_on_reply': False,
                'steps': [
                    {'type': 'CONDITION_REPLY', 'condition_time': '1 day'},
                    {'type': 'EMAIL', 'subject': 'No path', 'body': 'no', 'condition_branch': 'no', 'condition_parent_index': 0},
                    {'type': 'EMAIL', 'subject': 'Yes path', 'body': 'yes', 'condition_branch': 'yes', 'condition_parent_index': 0},
                ]
            },
        )
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender-condition-yes@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign.connected_account = account
        campaign.save(update_fields=['connected_account'])

        condition_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='CONDITION_REPLY',
            delay_minutes=0,
        )
        no_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='No path',
            template_body='no',
        )
        yes_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=3,
            channel_type='EMAIL',
            delay_minutes=1,
            template_subject='Yes path',
            template_body='yes',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='condition-yes@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=condition_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
            last_sent_message_id='yes-mid-123',
        )

        with patch('campaigns.tasks.check_for_replies', return_value={'yes-mid-123': 'thanks'}):
            process_active_leads_once(now=timezone.now())

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'ACTIVE')
        self.assertEqual(campaign_lead.current_step_id, yes_step.id)
        self.assertNotEqual(campaign_lead.current_step_id, no_step.id)
        self.assertGreaterEqual(campaign_lead.next_execution_time, timezone.now())
        self.assertIsNotNone(campaign_lead.last_replied_at)

    def test_condition_reply_routes_to_no_branch_and_skips_yes_branch(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Condition reply no branch',
            status='ACTIVE',
            settings={
                'steps': [
                    {'type': 'CONDITION_REPLY', 'condition_time': '1 day'},
                    {'type': 'EMAIL', 'subject': 'No path', 'body': 'no', 'condition_branch': 'no', 'condition_parent_index': 0},
                    {'type': 'EMAIL', 'subject': 'Yes path', 'body': 'yes', 'condition_branch': 'yes', 'condition_parent_index': 0},
                ]
            },
        )
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender-condition-no@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign.connected_account = account
        campaign.save(update_fields=['connected_account'])

        condition_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='CONDITION_REPLY',
            delay_minutes=0,
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='No path',
            template_body='no',
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=3,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Yes path',
            template_body='yes',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='condition-no@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=condition_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
            last_sent_message_id='no-mid-123',
        )

        with patch('campaigns.tasks.send_email_step.delay', side_effect=lambda cid, sid: send_email_step(cid, sid)):
            with patch('campaigns.tasks.check_for_replies', return_value={}):
                with patch('campaigns.tasks.send_gmail', return_value='no-path-msg') as mocked_send:
                    process_active_leads_once(now=timezone.now())

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'FINISHED')
        self.assertEqual(campaign_lead.last_sent_message_id, 'no-path-msg')
        self.assertEqual(mocked_send.call_count, 1)
        self.assertEqual(mocked_send.call_args[0][2], 'No path')

    def test_condition_reply_finishes_when_no_reply_and_no_no_branch(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Condition reply no-no-branch',
            status='ACTIVE',
            settings={
                'steps': [
                    {'type': 'CONDITION_REPLY', 'condition_time': '1 day'},
                    {'type': 'EMAIL', 'subject': 'Yes path', 'body': 'yes', 'condition_branch': 'yes', 'condition_parent_index': 0},
                ]
            },
        )
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender-condition-nobranch@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign.connected_account = account
        campaign.save(update_fields=['connected_account'])

        condition_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='CONDITION_REPLY',
            delay_minutes=0,
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Yes path',
            template_body='yes',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='condition-nobranch@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=condition_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
            last_sent_message_id='nobranch-mid-123',
        )

        with patch('campaigns.tasks.check_for_replies', return_value={}):
            process_active_leads_once(now=timezone.now())

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'FINISHED')
        self.assertIsNone(campaign_lead.current_step_id)

    def test_condition_open_waits_for_window_before_routing_to_no_branch(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Condition open wait flow',
            status='ACTIVE',
            settings={
                'steps': [
                    {'type': 'CONDITION_OPEN', 'condition_time': '1 day'},
                    {'type': 'EMAIL', 'subject': 'No path', 'body': 'no', 'condition_branch': 'no', 'condition_parent_index': 0},
                ]
            },
        )
        condition_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='CONDITION_OPEN',
            delay_minutes=1440,
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='No path',
            template_body='no',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='condition-open@acme.test',
        )
        next_check = timezone.now() + timedelta(hours=1)
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=condition_step,
            status='ACTIVE',
            next_execution_time=next_check,
        )

        _execute_condition_event_step(campaign_lead, condition_step, event_detected=False, now=timezone.now())

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.current_step_id, condition_step.id)
        self.assertEqual(campaign_lead.status, 'ACTIVE')
        self.assertEqual(campaign_lead.next_execution_time, next_check)

    def test_condition_click_waits_for_window_before_routing_to_no_branch(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Condition click wait flow',
            status='ACTIVE',
            settings={
                'steps': [
                    {'type': 'CONDITION_CLICK', 'condition_time': '1 day'},
                    {'type': 'EMAIL', 'subject': 'No path', 'body': 'no', 'condition_branch': 'no', 'condition_parent_index': 0},
                ]
            },
        )
        condition_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='CONDITION_CLICK',
            delay_minutes=1440,
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='No path',
            template_body='no',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='condition-click@acme.test',
        )
        next_check = timezone.now() + timedelta(hours=1)
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=condition_step,
            status='ACTIVE',
            next_execution_time=next_check,
        )

        _execute_condition_event_step(campaign_lead, condition_step, event_detected=False, now=timezone.now())

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.current_step_id, condition_step.id)
        self.assertEqual(campaign_lead.status, 'ACTIVE')
        self.assertEqual(campaign_lead.next_execution_time, next_check)

    def test_condition_event_matched_without_yes_branch_skips_no_branch(self):
        for channel_type in ('CONDITION_OPEN', 'CONDITION_CLICK'):
            with self.subTest(channel_type=channel_type, has_post_step=True):
                campaign = Campaign.objects.create(
                    organization=self.organization,
                    name=f'{channel_type} matched skips no branch',
                    status='ACTIVE',
                    settings={
                        'steps': [
                            {'type': channel_type, 'condition_time': '1 day'},
                            {
                                'type': 'EMAIL',
                                'subject': 'No path',
                                'body': 'no',
                                'condition_branch': 'no',
                                'condition_parent_index': 0,
                            },
                            {'type': 'EMAIL', 'subject': 'After condition', 'body': 'post'},
                        ]
                    },
                )
                condition_step = SequenceStep.objects.create(
                    organization=self.organization,
                    campaign=campaign,
                    step_order=1,
                    channel_type=channel_type,
                    delay_minutes=1440,
                )
                SequenceStep.objects.create(
                    organization=self.organization,
                    campaign=campaign,
                    step_order=2,
                    channel_type='EMAIL',
                    delay_minutes=0,
                    template_subject='No path',
                    template_body='no',
                )
                post_step = SequenceStep.objects.create(
                    organization=self.organization,
                    campaign=campaign,
                    step_order=3,
                    channel_type='EMAIL',
                    delay_minutes=0,
                    template_subject='After condition',
                    template_body='post',
                )
                lead = Lead.objects.create(
                    organization=self.organization,
                    email=f'{channel_type.lower()}-post@acme.test',
                )
                campaign_lead = CampaignLead.objects.create(
                    organization=self.organization,
                    campaign=campaign,
                    lead=lead,
                    current_step=condition_step,
                    status='ACTIVE',
                    next_execution_time=timezone.now() + timedelta(hours=1),
                )

                _execute_condition_event_step(
                    campaign_lead, condition_step, event_detected=True, now=timezone.now()
                )

                campaign_lead.refresh_from_db()
                self.assertEqual(campaign_lead.current_step_id, post_step.id)
                self.assertEqual(campaign_lead.status, 'ACTIVE')

            with self.subTest(channel_type=channel_type, has_post_step=False):
                campaign = Campaign.objects.create(
                    organization=self.organization,
                    name=f'{channel_type} matched finishes without post step',
                    status='ACTIVE',
                    settings={
                        'steps': [
                            {'type': channel_type, 'condition_time': '1 day'},
                            {
                                'type': 'EMAIL',
                                'subject': 'No path',
                                'body': 'no',
                                'condition_branch': 'no',
                                'condition_parent_index': 0,
                            },
                        ]
                    },
                )
                condition_step = SequenceStep.objects.create(
                    organization=self.organization,
                    campaign=campaign,
                    step_order=1,
                    channel_type=channel_type,
                    delay_minutes=1440,
                )
                SequenceStep.objects.create(
                    organization=self.organization,
                    campaign=campaign,
                    step_order=2,
                    channel_type='EMAIL',
                    delay_minutes=0,
                    template_subject='No path',
                    template_body='no',
                )
                lead = Lead.objects.create(
                    organization=self.organization,
                    email=f'{channel_type.lower()}-finish@acme.test',
                )
                campaign_lead = CampaignLead.objects.create(
                    organization=self.organization,
                    campaign=campaign,
                    lead=lead,
                    current_step=condition_step,
                    status='ACTIVE',
                    next_execution_time=timezone.now() + timedelta(hours=1),
                )

                _execute_condition_event_step(
                    campaign_lead, condition_step, event_detected=True, now=timezone.now()
                )

                campaign_lead.refresh_from_db()
                self.assertIsNone(campaign_lead.current_step_id)
                self.assertEqual(campaign_lead.status, 'FINISHED')

    def _create_reply_setting_case(self, name, email, stop_on_reply):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name=name,
            status='ACTIVE',
            settings={'stop_on_reply': stop_on_reply},
        )
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address=f'{name.lower().replace(" ", "-")}@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign.connected_account = account
        campaign.save(update_fields=['connected_account'])
        step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='WAIT',
            delay_minutes=30,
        )
        lead = Lead.objects.create(organization=self.organization, email=email)
        scheduled_at = timezone.now() + timedelta(minutes=20)
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=step,
            status='ACTIVE',
            next_execution_time=scheduled_at,
            last_sent_message_id=f'{name.lower().replace(" ", "-")}-message',
        )
        return campaign_lead, step, scheduled_at

    @override_settings(ENABLE_AUTO_REPLY_DETECTION=True)
    def test_poll_replies_respects_stop_on_reply_true(self):
        campaign_lead, _, _ = self._create_reply_setting_case(
            'Poll stops on reply',
            'poll-stop-true@acme.test',
            True,
        )
        message_id = campaign_lead.last_sent_message_id
        with patch('campaigns.tasks.check_for_replies', return_value={message_id: 'replied'}):
            poll_gmail_for_replies()

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'REPLIED')
        self.assertIsNone(campaign_lead.current_step_id)
        self.assertIsNone(campaign_lead.next_execution_time)
        self.assertIsNotNone(campaign_lead.last_replied_at)

    @override_settings(ENABLE_AUTO_REPLY_DETECTION=True)
    def test_poll_replies_preserves_schedule_when_stop_on_reply_false(self):
        campaign_lead, step, scheduled_at = self._create_reply_setting_case(
            'Poll continues on reply',
            'poll-stop-false@acme.test',
            False,
        )
        message_id = campaign_lead.last_sent_message_id
        with patch('campaigns.tasks.check_for_replies', return_value={message_id: 'replied'}):
            poll_gmail_for_replies()

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'ACTIVE')
        self.assertEqual(campaign_lead.current_step_id, step.id)
        self.assertEqual(campaign_lead.next_execution_time, scheduled_at)
        self.assertIsNotNone(campaign_lead.last_replied_at)

        original_reply = campaign_lead.last_replied_at
        with patch('campaigns.tasks.check_for_replies', return_value={message_id: 'replied'}) as check, patch(
            'campaigns.tasks.analyze_reply',
        ) as classify:
            self.assertEqual(poll_gmail_for_replies(), 'Detected 0 new replies.')
        check.assert_called_once()
        classify.assert_not_called()
        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.last_replied_at, original_reply)
        self.assertEqual(campaign_lead.next_execution_time, scheduled_at)


    def test_email_webhook_respects_stop_on_reply_true(self):
        campaign_lead, _, _ = self._create_reply_setting_case(
            'Webhook stops on reply',
            'webhook-stop-true@acme.test',
            True,
        )
        response = self._post_webhook({
            'event': 'reply',
            'email': 'webhook-stop-true@acme.test',
            'message_id': campaign_lead.last_sent_message_id,
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'REPLIED')
        self.assertIsNone(campaign_lead.current_step_id)
        self.assertIsNone(campaign_lead.next_execution_time)
        self.assertIsNotNone(campaign_lead.last_replied_at)

    def test_email_webhook_preserves_schedule_when_stop_on_reply_false(self):
        campaign_lead, step, scheduled_at = self._create_reply_setting_case(
            'Webhook continues on reply',
            'webhook-stop-false@acme.test',
            False,
        )
        response = self._post_webhook({
            'event': 'reply',
            'email': 'webhook-stop-false@acme.test',
            'message_id': campaign_lead.last_sent_message_id,
        })
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'ACTIVE')
        self.assertEqual(campaign_lead.current_step_id, step.id)
        self.assertEqual(campaign_lead.next_execution_time, scheduled_at)
        self.assertIsNotNone(campaign_lead.last_replied_at)

    def test_email_webhook_routes_reply_to_yes_branch_before_stop_setting(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Webhook reply yes branch',
            status='ACTIVE',
            settings={
                'stop_on_reply': True,
                'steps': [
                    {'type': 'CONDITION_REPLY', 'condition_time': '1 day'},
                    {
                        'type': 'EMAIL',
                        'subject': 'No path',
                        'body': 'no',
                        'condition_branch': 'no',
                        'condition_parent_index': 0,
                    },
                    {
                        'type': 'EMAIL',
                        'subject': 'Yes path',
                        'body': 'yes',
                        'condition_branch': 'yes',
                        'condition_parent_index': 0,
                    },
                ],
            },
        )
        condition_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='CONDITION_REPLY',
            delay_minutes=0,
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='No path',
            template_body='no',
        )
        yes_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=3,
            channel_type='EMAIL',
            delay_minutes=15,
            template_subject='Yes path',
            template_body='yes',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='webhook-yes-branch@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=condition_step,
            status='ACTIVE',
            next_execution_time=timezone.now() + timedelta(minutes=5),
            last_sent_message_id='webhook-yes-branch-message',
        )

        response = self._post_webhook({
            'event': 'reply',
            'email': 'webhook-yes-branch@acme.test',
            'message_id': 'webhook-yes-branch-message',
        })

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'ACTIVE')
        self.assertEqual(campaign_lead.current_step_id, yes_step.id)
        self.assertIsNotNone(campaign_lead.last_replied_at)

    def test_condition_reply_continues_when_stop_on_reply_false_without_yes_branch(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Condition reply continues',
            status='ACTIVE',
            settings={
                'stop_on_reply': False,
                'steps': [
                    {'type': 'CONDITION_REPLY'},
                    {
                        'type': 'EMAIL',
                        'subject': 'No path',
                        'body': 'no',
                        'condition_branch': 'no',
                        'condition_parent_index': 0,
                    },
                    {'type': 'WAIT', 'delay_value': 15, 'delay_unit': 'minutes'},
                ],
            },
        )
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='condition-continue-sender@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign.connected_account = account
        campaign.save(update_fields=['connected_account'])
        condition_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='CONDITION_REPLY',
            delay_minutes=0,
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='No path',
            template_body='no',
        )
        next_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=3,
            channel_type='WAIT',
            delay_minutes=15,
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='condition-continue@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=condition_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
            last_sent_message_id='condition-continue-message',
        )

        with patch(
            'campaigns.tasks.check_for_replies',
            return_value={'condition-continue-message': 'replied'},
        ):
            _execute_condition_reply_step(campaign_lead, condition_step, now=timezone.now())

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'ACTIVE')
        self.assertEqual(campaign_lead.current_step_id, next_step.id)
        self.assertGreater(campaign_lead.next_execution_time, timezone.now())
        self.assertIsNotNone(campaign_lead.last_replied_at)

    def _create_nested_condition_campaign(self, *, include_trunk=False, include_b_no=False):
        raw_steps = [
            {'type': 'CONDITION_OPEN', 'condition_time': '1 day'},
            {
                'type': 'CONDITION_CLICK',
                'condition_time': '1 day',
                'condition_branch': 'yes',
                'condition_parent_index': 0,
            },
            {
                'type': 'EMAIL',
                'subject': 'B Yes email',
                'body': 'yes',
                'condition_branch': 'yes',
                'condition_parent_index': 1,
            },
        ]
        if include_b_no:
            raw_steps.append({
                'type': 'EMAIL',
                'subject': 'B No email',
                'body': 'b-no',
                'condition_branch': 'no',
                'condition_parent_index': 1,
            })
        raw_steps.append({
            'type': 'EMAIL',
            'subject': 'A No email',
            'body': 'a-no',
            'condition_branch': 'no',
            'condition_parent_index': 0,
        })
        if include_trunk:
            raw_steps.append({'type': 'WAIT', 'delay_value': 15, 'delay_unit': 'minutes'})

        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Nested condition campaign',
            status='ACTIVE',
            settings={'steps': raw_steps},
        )
        steps = []
        for idx, raw in enumerate(raw_steps):
            steps.append(SequenceStep.objects.create(
                organization=self.organization,
                campaign=campaign,
                step_order=idx + 1,
                channel_type=raw['type'],
                delay_minutes=15 if raw['type'] == 'WAIT' else 0,
                template_subject=raw.get('subject', ''),
                template_body=raw.get('body', ''),
            ))
        return campaign, steps

    def test_nested_yes_branch_finishes_without_activating_outer_no_branch(self):
        campaign, steps = self._create_nested_condition_campaign(include_trunk=False)
        e_step = steps[2]
        lead = Lead.objects.create(
            organization=self.organization,
            email='nested-finish@acme.test',
        )
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=e_step,
            status='ACTIVE',
        )

        _advance_to_next_step(clead, e_step, now=timezone.now())

        clead.refresh_from_db()
        self.assertEqual(clead.status, 'FINISHED')
        self.assertIsNone(clead.current_step_id)

    def test_nested_yes_and_no_branches_skip_outer_no_and_reach_trunk_step(self):
        campaign, steps = self._create_nested_condition_campaign(
            include_trunk=True,
            include_b_no=True,
        )
        e_step = steps[2]
        b_no_step = steps[3]
        trunk_step = steps[5]

        for label, completed_step in (('yes', e_step), ('b-no', b_no_step)):
            lead = Lead.objects.create(
                organization=self.organization,
                email=f'nested-{label}@acme.test',
            )
            clead = CampaignLead.objects.create(
                organization=self.organization,
                campaign=campaign,
                lead=lead,
                current_step=completed_step,
                status='ACTIVE',
            )

            _advance_to_next_step(clead, completed_step, now=timezone.now())

            clead.refresh_from_db()
            self.assertEqual(clead.status, 'ACTIVE')
            self.assertEqual(clead.current_step_id, trunk_step.id)

    def test_advance_to_next_step_guards_against_cyclic_branch_parents(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Cyclic branch campaign',
            status='ACTIVE',
            settings={
                'steps': [
                    {
                        'type': 'CONDITION_OPEN',
                        'condition_branch': 'yes',
                        'condition_parent_index': 1,
                    },
                    {
                        'type': 'EMAIL',
                        'subject': 'Cycle step',
                        'body': 'body',
                        'condition_branch': 'yes',
                        'condition_parent_index': 0,
                    },
                    {'type': 'WAIT', 'delay_value': 5, 'delay_unit': 'minutes'},
                ],
            },
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='CONDITION_OPEN',
            delay_minutes=0,
        )
        completed_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='EMAIL',
            delay_minutes=0,
        )
        wait_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=3,
            channel_type='WAIT',
            delay_minutes=5,
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='cyclic-branch@acme.test',
        )
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=completed_step,
            status='ACTIVE',
        )

        _advance_to_next_step(clead, completed_step, now=timezone.now())

        clead.refresh_from_db()
        self.assertEqual(clead.status, 'ACTIVE')
        self.assertEqual(clead.current_step_id, wait_step.id)


    @override_settings(ENABLE_AUTO_REPLY_DETECTION=True)
    def test_poll_replies_defers_terminal_status_when_reply_yes_branch_exists(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Reply polling defer branch',
            status='ACTIVE',
            settings={
                'steps': [
                    {'type': 'EMAIL', 'subject': 'First', 'body': 'x'},
                    {'type': 'CONDITION_REPLY', 'condition_time': '1 day'},
                    {'type': 'EMAIL', 'subject': 'Yes path', 'body': 'yes', 'condition_branch': 'yes', 'condition_parent_index': 1},
                ]
            },
        )
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender-poll-branch@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign.connected_account = account
        campaign.save(update_fields=['connected_account'])

        condition_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='CONDITION_REPLY',
            delay_minutes=0,
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='poll-branch@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=condition_step,
            status='ACTIVE',
            next_execution_time=timezone.now() + timedelta(hours=1),
            last_sent_message_id='poll-mid-123',
        )

        with patch('campaigns.tasks.check_for_replies', return_value={'poll-mid-123': 'replied'}):
            poll_gmail_for_replies()

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'ACTIVE')

    @override_settings(ENABLE_AUTO_REPLY_DETECTION=True)
    def test_poll_replies_handles_finished_leads(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Reply polling finished',
            status='COMPLETED',
        )
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender-finished@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign.connected_account = account
        campaign.save(update_fields=['connected_account'])
        lead = Lead.objects.create(
            organization=self.organization,
            email='finished-lead@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            status='FINISHED',
            last_sent_message_id='finished-mid',
        )

        with patch('campaigns.tasks.check_for_replies', return_value={'finished-mid': 'replied'}):
            poll_gmail_for_replies()

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'REPLIED')

    @override_settings(ENABLE_AUTO_BOUNCE_DETECTION=True)
    def test_check_imap_bounces_marks_matching_campaign_lead_bounced(self):
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender-bounce@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Bounce polling flow',
            status='ACTIVE',
            connected_account=account,
        )
        step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='World',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='bounced-lead@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=step,
            status='ACTIVE',
            next_execution_time=timezone.now() + timedelta(minutes=10),
            last_sent_message_id='sent-mid-1',
        )

        with patch(
            'campaigns.tasks.find_gmail_bounce_candidates',
            return_value=[{'message_id': 'bounce-1', 'failed_recipients': ['bounced-lead@acme.test']}],
        ) as mocked_find:
            with patch('campaigns.tasks.mark_gmail_message_as_read') as mocked_mark_read:
                with patch('campaigns.tasks.notify_email_bounced') as mocked_notify:
                    result = check_imap_bounces()

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'BOUNCED')
        self.assertIsNone(campaign_lead.current_step)
        self.assertIsNone(campaign_lead.next_execution_time)
        self.assertIn('marked 1 campaign leads as BOUNCED', result)
        mocked_find.assert_called_once_with(account)
        mocked_mark_read.assert_called_once_with(account, 'bounce-1')
        mocked_notify.assert_called_once_with(self.organization.id, 'bounced-lead@acme.test')

    @override_settings(ENABLE_AUTO_BOUNCE_DETECTION=True)
    def test_check_imap_bounces_marks_unmatched_message_as_read(self):
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender-unmatched@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Bounce unmatched flow',
            status='ACTIVE',
            connected_account=account,
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='World',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='safe-lead@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            status='ACTIVE',
            last_sent_message_id='sent-mid-2',
        )

        with patch(
            'campaigns.tasks.find_gmail_bounce_candidates',
            return_value=[{'message_id': 'bounce-404', 'failed_recipients': ['missing@acme.test']}],
        ):
            with patch('campaigns.tasks.mark_gmail_message_as_read') as mocked_mark_read:
                with patch('campaigns.tasks.notify_email_bounced') as mocked_notify:
                    result = check_imap_bounces()

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'ACTIVE')
        self.assertIn('marked 0 campaign leads as BOUNCED', result)
        mocked_mark_read.assert_called_once_with(account, 'bounce-404')
        mocked_notify.assert_not_called()

    @override_settings(ENABLE_AUTO_BOUNCE_DETECTION=True)
    def test_check_imap_bounces_supports_custom_imap_accounts(self):
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='custom-bounce@acme.test',
            provider='CUSTOM',
            smtp_host='smtp.acme.test',
            smtp_port=587,
            smtp_username='smtp-user',
            smtp_password='smtp-pass',
            smtp_use_tls=True,
            smtp_use_ssl=False,
            imap_host='imap.acme.test',
            imap_port=993,
            imap_username='imap-user',
            imap_password='imap-pass',
            imap_use_ssl=True,
        )
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Custom bounce polling flow',
            status='ACTIVE',
            connected_account=account,
        )
        step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='World',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='custom-bounced@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=step,
            status='ACTIVE',
            next_execution_time=timezone.now() + timedelta(minutes=10),
            last_sent_message_id='custom-mid-1',
        )

        with patch(
            'campaigns.tasks.find_imap_bounce_candidates',
            return_value=[{'message_id': 'imap-bounce-1', 'failed_recipients': ['custom-bounced@acme.test']}],
        ) as mocked_find:
            with patch('campaigns.tasks.mark_imap_message_as_read') as mocked_mark_read:
                result = check_imap_bounces()

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'BOUNCED')
        self.assertIsNone(campaign_lead.current_step)
        self.assertIn('marked 1 campaign leads as BOUNCED', result)
        mocked_find.assert_called_once_with(account)
        mocked_mark_read.assert_called_once_with(account, 'imap-bounce-1')

    def _polled_accounts(self, provider, leads, **account_fields):
        """Enroll one lead per dict in `leads` and return the account plus the ones polled over IMAP."""
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='poll-target@acme.test',
            provider=provider,
            **{'imap_host': 'imap.acme.test', 'imap_port': 993, **account_fields},
        )
        campaign = Campaign.objects.create(
            organization=self.organization, name='Bounce selection', status='ACTIVE', connected_account=account,
        )
        for index, fields in enumerate(leads):
            lead = Lead.objects.create(organization=self.organization, email=f'poll-lead-{index}@acme.test')
            CampaignLead.objects.create(
                organization=self.organization, campaign=campaign, lead=lead, **{'status': 'ACTIVE', **fields},
            )
        with (
            self.settings(ENABLE_AUTO_BOUNCE_DETECTION=True),
            patch('campaigns.tasks.find_imap_bounce_candidates', return_value=[]) as mocked_find,
        ):
            check_imap_bounces()
        return account, [call.args[0] for call in mocked_find.call_args_list]

    def test_check_imap_bounces_polls_account_with_only_sent_message_ids(self):
        # The unsent lead must not hide the account: both conditions apply to the same lead.
        account, polled = self._polled_accounts('CUSTOM', [{'sent_message_ids': ['mid-1']}, {}])
        self.assertEqual(polled, [account])

    def test_check_imap_bounces_polls_account_once_for_many_sent_leads(self):
        account, polled = self._polled_accounts(
            'CUSTOM', [{'sent_message_ids': ['mid-1']}, {'last_sent_message_id': 'mid-2'}],
        )
        self.assertEqual(polled, [account])

    def test_check_imap_bounces_skips_account_without_an_open_sent_lead(self):
        _, polled = self._polled_accounts('CUSTOM', [{'sent_message_ids': ['mid-1'], 'status': 'BOUNCED'}, {}])
        self.assertEqual(polled, [])

    def test_check_imap_bounces_polls_smtp_accounts(self):
        account, polled = self._polled_accounts('SMTP', [{'last_sent_message_id': 'mid-1'}])
        self.assertEqual(polled, [account])

    def test_check_imap_bounces_skips_smtp_account_without_imap(self):
        _, polled = self._polled_accounts(
            'SMTP', [{'last_sent_message_id': 'mid-1'}], imap_host=None, imap_port=None,
        )
        self.assertEqual(polled, [])

    @override_settings(ENABLE_AUTO_BOUNCE_DETECTION=True)
    def test_check_imap_bounces_keeps_message_unread_when_processing_fails(self):
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender-processing-error@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Bounce processing error flow',
            status='ACTIVE',
            connected_account=account,
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='World',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='error-lead@acme.test',
        )
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            status='ACTIVE',
            last_sent_message_id='sent-mid-error',
        )

        with patch(
            'campaigns.tasks.find_gmail_bounce_candidates',
            return_value=[{'message_id': 'bounce-error', 'failed_recipients': ['error-lead@acme.test']}],
        ):
            with patch(
                'campaigns.tasks._mark_matching_account_leads_bounced',
                side_effect=RuntimeError('db unavailable'),
            ):
                with patch('campaigns.tasks.mark_gmail_message_as_read') as mocked_mark_read:
                    result = check_imap_bounces()

        self.assertIn('marked 0 campaign leads as BOUNCED', result)
        mocked_mark_read.assert_not_called()

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_launch_action_activates_campaign_and_triggers_processing(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Launch flow',
            status='DRAFT',
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='Hello there',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='launchlead@acme.test',
        )
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            status='ENROLLED',
        )

        with patch(
            'campaigns.tasks.process_active_leads_once',
            return_value=0,
        ) as mocked_process_once:
            with patch('campaigns.tasks.process_active_leads.delay') as mocked_delay:
                response = self.client.post(
                    f'/api/v1/campaigns/{campaign.id}/launch/',
                    {},
                    format='json',
                )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, 'ACTIVE')
        mocked_process_once.assert_called_once_with(campaign_id=campaign.id)
        mocked_delay.assert_called_once()

    def test_enroll_batch_fetches_dedups_already_enrolled_and_uses_constant_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Batch enroll campaign',
            status='DRAFT',
        )
        leads = [
            Lead.objects.create(organization=self.organization, email=f'batch-{i}@acme.test')
            for i in range(6)
        ]

        # First batch: enroll 3 leads and capture exact DB query count
        with CaptureQueriesContext(connection) as first_ctx:
            first_resp = self.client.post(
                f'/api/v1/campaigns/{campaign.id}/enroll/',
                {'lead_ids': [str(leads[0].id), str(leads[1].id), str(leads[2].id)]},
                format='json',
            )
        self.assertEqual(first_resp.status_code, status.HTTP_200_OK)
        self.assertIn('Successfully enrolled 3 leads.', first_resp.data['message'])
        self.assertEqual(first_resp.data['total_enrolled'], 3)

        # Second batch: mix already-enrolled leads, duplicates of a new lead, and remaining leads
        with CaptureQueriesContext(connection) as second_ctx:
            second_resp = self.client.post(
                f'/api/v1/campaigns/{campaign.id}/enroll/',
                {
                    'lead_ids': [
                        str(leads[0].id),
                        str(leads[1].id),
                        str(leads[3].id),
                        str(leads[3].id),
                        str(leads[4].id),
                        str(leads[5].id),
                    ]
                },
                format='json',
            )
        self.assertEqual(second_resp.status_code, status.HTTP_200_OK)
        self.assertIn('Successfully enrolled 3 leads.', second_resp.data['message'])
        self.assertEqual(second_resp.data['total_enrolled'], 6)
        self.assertEqual(CampaignLead.objects.filter(campaign=campaign).count(), 6)

        # Query count stays constant regardless of batch size (no N+1 per-lead queries)
        self.assertEqual(len(first_ctx.captured_queries), len(second_ctx.captured_queries))

    def test_metrics_and_signal_counter_update_use_single_aggregate_query(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from campaigns.signals import _update_campaign_counters

        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Aggregate metrics campaign',
            status='ACTIVE',
        )
        now = timezone.now()
        statuses = ['ACTIVE', 'REPLIED', 'BOUNCED', 'FINISHED']
        for idx, st in enumerate(statuses):
            lead = Lead.objects.create(organization=self.organization, email=f'metric-{idx}@acme.test')
            CampaignLead.objects.create(
                organization=self.organization,
                campaign=campaign,
                lead=lead,
                status=st,
                last_opened_at=now if idx in (0, 1) else None,
                last_clicked_at=now if idx == 1 else None,
            )

        with self.assertNumQueries(2):
            _update_campaign_counters(campaign)

        campaign.refresh_from_db()
        self.assertEqual(campaign.leads_count, 4)
        self.assertEqual(campaign.sent_count, 4)
        self.assertEqual(campaign.open_count, 2)
        self.assertEqual(campaign.reply_count, 1)
        self.assertEqual(campaign.clicked_count, 1)
        self.assertEqual(campaign.bounced_count, 1)

        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(f'/api/v1/campaigns/{campaign.id}/metrics/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['total_leads'], 4)
        self.assertEqual(resp.data['active'], 1)
        self.assertEqual(resp.data['replied'], 1)
        self.assertEqual(resp.data['bounced'], 1)
        self.assertEqual(resp.data['opened'], 2)
        self.assertEqual(resp.data['clicked'], 1)
        self.assertEqual(resp.data['engagement_rate'], 50.0)
        self.assertEqual(resp.data['conversion_rate'], 25.0)
        self.assertEqual(resp.data['click_through_rate'], 25.0)

        campaignlead_count_queries = [
            q for q in ctx.captured_queries
            if 'campaigns_campaignlead' in q['sql'].lower() and 'count(' in q['sql'].lower()
        ]
        self.assertEqual(len(campaignlead_count_queries), 1)

    def test_enroll_rejects_non_list_lead_ids(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Invalid enrollment payload',
            status='DRAFT',
        )

        response = self.client.post(
            f'/api/v1/campaigns/{campaign.id}/enroll/',
            {'lead_ids': 'not-a-list'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('lead_ids', response.data['error'])
        self.assertFalse(CampaignLead.objects.filter(campaign=campaign).exists())

    def test_enroll_rejects_invalid_uuid_before_enrolling_any_leads(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Invalid enrollment UUID',
            status='DRAFT',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='valid-enrollment@acme.test',
        )

        response = self.client.post(
            f'/api/v1/campaigns/{campaign.id}/enroll/',
            {'lead_ids': [str(lead.id), 'not-a-valid-uuid']},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('lead_ids', response.data['error'])
        self.assertFalse(CampaignLead.objects.filter(campaign=campaign).exists())

    def test_enroll_rejects_non_string_uuid_values(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Non-string enrollment UUID',
            status='DRAFT',
        )

        response = self.client.post(
            f'/api/v1/campaigns/{campaign.id}/enroll/',
            {'lead_ids': [123]},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(CampaignLead.objects.filter(campaign=campaign).exists())

    def test_launch_rejects_campaign_without_sequence_steps(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Campaign without steps',
            status='DRAFT',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='no-steps@acme.test',
        )
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            status='ENROLLED',
        )

        with patch('campaigns.tasks.process_active_leads.delay') as mocked_delay:
            response = self.client.post(
                f'/api/v1/campaigns/{campaign.id}/launch/',
                {},
                format='json',
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('sequence steps', response.data['error'])
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, 'DRAFT')
        mocked_delay.assert_not_called()

    def test_launch_requires_enrolled_leads(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Launch flow empty',
            status='DRAFT',
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='Hello there',
        )
        response = self.client.post(f'/api/v1/campaigns/{campaign.id}/launch/', {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_pause_action_pauses_active_campaign(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Pause active campaign',
            status='ACTIVE',
        )

        response = self.client.post(f'/api/v1/campaigns/{campaign.id}/pause/', {}, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, 'PAUSED')
        self.assertEqual(response.data['status'], 'PAUSED')

    def test_pause_rejects_non_active_campaign(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Pause draft campaign',
            status='DRAFT',
        )

        response = self.client.post(f'/api/v1/campaigns/{campaign.id}/pause/', {}, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, 'DRAFT')

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_resume_action_activates_paused_campaign_and_triggers_processing(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Resume paused campaign',
            status='PAUSED',
        )

        SequenceStep.objects.create(
            campaign=campaign, organization=self.organization, step_order=1, channel_type='EMAIL',
        )
        with patch('campaigns.tasks.process_active_leads.delay') as mocked_delay:
            response = self.client.post(f'/api/v1/campaigns/{campaign.id}/resume/', {}, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, 'ACTIVE')
        self.assertEqual(response.data['status'], 'ACTIVE')
        mocked_delay.assert_called_once()

    def test_campaign_and_template_counters_are_read_only(self):
        for route, payload, fields in [
            ('campaigns', {'name': 'Outreach'},
             ['sent_count', 'open_count', 'reply_count', 'clicked_count', 'bounced_count']),
            ('email-templates', {'name': 'Intro', 'subject': 'Hello', 'body': 'Hi'}, ['usage_count']),
        ]:
            with self.subTest(route=route):
                url = f'/api/v1/{route}/'
                counters = dict.fromkeys(fields, 99)
                created = self.client.post(url, {**payload, **counters}, format='json')
                self.assertEqual(created.status_code, 201, created.data)
                updated = self.client.patch(f"{url}{created.data['id']}/", counters, format='json')
                self.assertEqual(updated.status_code, 200, updated.data)
                for field in fields:
                    self.assertEqual(created.data[field], 0)
                    self.assertEqual(updated.data[field], 0)

    @patch('campaigns.tasks.process_active_leads.delay')
    def test_resume_requires_steps_and_a_valid_sender(self, enqueue):
        campaign = Campaign.objects.create(organization=self.organization, name='Paused', status='PAUSED')
        url = f'/api/v1/campaigns/{campaign.id}/'
        self.assertEqual(self.client.post(url + 'resume/').status_code, 400)
        SequenceStep.objects.create(
            campaign=campaign, organization=self.organization, step_order=1, channel_type='EMAIL',
        )
        teammate = User.objects.create_user(email='other@acme.test', organization=self.organization)
        for org, owner in [(self.organization, teammate), (Organization.objects.create(name='Other'), self.user)]:
            account = ConnectedEmailAccount.objects.create(
                organization=org, connected_by=owner, email_address=owner.email,
            )
            campaign.connected_account = account
            campaign.save(update_fields=['connected_account'])
            self.assertEqual(self.client.post(url + 'resume/').status_code, 400)
            clone = self.client.post(url + 'duplicate/')
            self.assertEqual(clone.status_code, 201, clone.data)
            self.assertIsNone(Campaign.objects.get(pk=clone.data['id']).connected_account_id)

        account.delete()
        self.assertEqual(self.client.post(url + 'resume/').status_code, 400)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, 'PAUSED')
        enqueue.assert_not_called()

        replacement = ConnectedEmailAccount.objects.create(
            organization=self.organization, connected_by=self.user, email_address=self.user.email,
        )
        updated = self.client.patch(url, {'connected_account_id': str(replacement.pk)}, format='json')
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(self.client.post(url + 'resume/').status_code, 200)
        enqueue.assert_called_once()

    def test_resume_rejects_non_paused_campaign(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Resume active campaign',
            status='ACTIVE',
        )

        response = self.client.post(f'/api/v1/campaigns/{campaign.id}/resume/', {}, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, 'ACTIVE')

    def test_condition_time_is_mapped_to_delay_minutes(self):
        payload = {
            'name': 'Condition delay mapping',
            'status': 'DRAFT',
            'settings': {
                'steps': [
                    {'type': 'CONDITION_REPLY', 'condition_time': '2 days'},
                ],
            },
            'steps': [
                {'type': 'CONDITION_REPLY', 'condition_time': '2 days'},
            ],
        }
        response = self.client.post('/api/v1/campaigns/', payload, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        campaign = Campaign.objects.get(id=response.data['id'])
        step = campaign.steps.first()
        self.assertIsNotNone(step)
        self.assertEqual(step.delay_minutes, 2880)

    def test_launch_rejects_sender_account_owned_by_another_user(self):
        teammate = User.objects.create_user(
            email='teammate3@acme.test',
            password='StrongPass123!',
            organization=self.organization,
            role='USER',
        )
        teammate_account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=teammate,
            email_address='teammate3@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Launch with foreign sender',
            status='DRAFT',
            connected_account=teammate_account,
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='launch-owner-check@acme.test',
        )
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            status='ENROLLED',
        )

        response = self.client.post(f'/api/v1/campaigns/{campaign.id}/launch/', {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, 'DRAFT')

    @override_settings(CRON_SECRET='tick-secret')
    def test_cron_tick_rejects_missing_or_wrong_secret(self):
        self.client.force_authenticate(user=None)
        for headers in ({}, {'HTTP_X_CRON_SECRET': 'wrong'}):
            response = self.client.post('/api/v1/cron/tick/', **headers)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @override_settings(CRON_SECRET='')
    def test_cron_tick_disabled_without_configured_secret(self):
        self.client.force_authenticate(user=None)
        response = self.client.post('/api/v1/cron/tick/', HTTP_X_CRON_SECRET='')
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @override_settings(CRON_SECRET='tick-secret')
    def test_cron_tick_sanitizes_independent_task_failures(self):
        self.client.force_authenticate(user=None)
        tasks = {
            'warmup': 'update_warmup_limits',
            'processed_leads': 'process_active_leads_once',
            'replies': 'poll_gmail_for_replies',
            'bounces': 'check_imap_bounces',
        }
        for failed in (('warmup',), ('replies',), ('bounces',), ('warmup', 'replies', 'bounces')):
            with self.subTest(failed=failed), patch.multiple(
                'campaigns.tasks', **{name: DEFAULT for name in tasks.values()}
            ) as mocks, self.assertLogs('campaigns.views', level='ERROR') as logs:
                expected = {}
                for index, (key, name) in enumerate(tasks.items(), 1):
                    expected[key] = index
                    mocks[name].return_value = index
                for key in failed:
                    mocks[tasks[key]].side_effect = RuntimeError(f'private-cron-{key}')
                    expected[key] = 'error'
                response = self.client.post('/api/v1/cron/tick/', HTTP_X_CRON_SECRET='tick-secret')
                self.assertEqual(response.status_code, 200)
                for operation in mocks.values():
                    operation.assert_called_once()
                logged = [str(r.exc_info[1]) for r in logs.records if r.exc_info]
                for key in failed:
                    self.assertIn(f'private-cron-{key}', logged)
                self.assertNotIn('private-cron-', response.content.decode())
                self.assertEqual(response.json(), expected)

    @override_settings(CRON_SECRET='tick-secret')
    def test_cron_tick_runs_scheduler_with_valid_secret(self):
        self.client.force_authenticate(user=None)
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            email_address='warming@acme.test',
            warmup_enabled=True,
            warmup_start_date=timezone.now().date() - timedelta(days=1),
            warmup_day=1,
            daily_send_limit=10,
        )

        def process_leads(**kwargs):
            account.refresh_from_db()
            self.assertEqual(account.warmup_day, 2)
            self.assertEqual(account.daily_send_limit, 15)
            return 3

        with patch('campaigns.tasks.process_active_leads_once', side_effect=process_leads) as process, \
                patch('campaigns.tasks.poll_gmail_for_replies', return_value='0 replies') as replies, \
                patch('campaigns.tasks.check_imap_bounces', side_effect=RuntimeError('imap down')), \
                self.assertLogs('campaigns.views', level='ERROR') as logs:
            response = self.client.post('/api/v1/cron/tick/', HTTP_X_CRON_SECRET='tick-secret')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        process.assert_called_once()
        replies.assert_called_once()
        self.assertEqual(response.data['warmup'], 1)
        self.assertEqual(response.data['processed_leads'], 3)
        self.assertEqual(response.data['replies'], '0 replies')
        self.assertTrue(any(r.exc_info and str(r.exc_info[1]) == 'imap down' for r in logs.records))
        self.assertEqual(response.data['bounces'], 'error')
        self.assertNotIn('imap down', response.content.decode())

    def test_email_webhook_logs_processing_errors(self):
        with patch('campaigns.views.CampaignLead.objects.all_tenants', side_effect=RuntimeError('boom')):
            with self.assertLogs('campaigns.views', level='ERROR') as logs:
                response = self._post_webhook({'event': 'open', 'email': 'lead@acme.test'})

        self.assertEqual(
            response.status_code, 
            status.HTTP_500_INTERNAL_SERVER_ERROR
        )
        self.assertTrue(
            any('Webhook processing error for event=open email=lead@acme.test' in entry for entry in logs.output)
        )

    def test_email_webhook_normalizes_recipient_email(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Webhook recipient matching',
            status='ACTIVE',
        )
        events = (
            ('open', 'last_opened_at', 'ACTIVE'),
            ('click', 'last_clicked_at', 'ACTIVE'),
            ('reply', 'last_replied_at', 'REPLIED'),
            ('bounce', None, 'BOUNCED'),
        )

        for event, timestamp_field, expected_status in events:
            email_pairs = (
                (f'{event}-case@Acme.test', f'{event}-CASE@acme.test'),
                (f'{event}-trim@acme.test', f' \t{event}-trim@acme.test '),
                (f'{event}-both@acme.test', f' {event}-BOTH@Acme.test\t '),
            )
            for stored_email, webhook_email in email_pairs:
                with self.subTest(event=event, email=webhook_email):
                    lead = Lead.objects.create(
                        organization=self.organization,
                        email=stored_email,
                    )
                    campaign_lead = CampaignLead.objects.create(
                        organization=self.organization,
                        campaign=campaign,
                        lead=lead,
                        status='ACTIVE',
                    )

                    payload = {'event': event, 'email': webhook_email}
                    with patch('campaigns.tasks.notify_email_bounced'):
                        response = self._post_webhook(payload)

                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    campaign_lead.refresh_from_db()
                    self.assertEqual(campaign_lead.status, expected_status)
                    if timestamp_field:
                        self.assertIsNotNone(
                            getattr(campaign_lead, timestamp_field)
                        )

    def test_email_webhook_bounce_marks_lead_bounced_and_stops_sequence(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Webhook bounce flow',
            status='ACTIVE',
        )
        step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hi',
            template_body='Body',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='webhook-bounce@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=step,
            status='ACTIVE',
            next_execution_time=timezone.now() + timedelta(minutes=5),
        )

        with patch('campaigns.tasks.notify_email_bounced') as mocked_notify:
            response = self._post_webhook({'event': 'bounce', 'email': 'webhook-bounce@acme.test'})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'BOUNCED')
        self.assertIsNone(campaign_lead.current_step)
        self.assertIsNone(campaign_lead.next_execution_time)
        mocked_notify.assert_called_once_with(self.organization.id, 'webhook-bounce@acme.test')

    def test_email_webhook_persists_bounce_metadata(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Bounce metadata flow',
            status='ACTIVE',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='bounce@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            status='ACTIVE',
            last_sent_message_id='msg-123',
        )

        response = self._post_webhook({
            'event': 'bounce',
            'email': 'bounce@acme.test',
            'message_id': 'msg-123',
            'bounce': {
                'type': 'soft',
                'code': 'mailbox_full',
                'reason': 'Mailbox full',
            },
        })

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'BOUNCED')
        self.assertEqual(campaign_lead.bounce_type, 'soft')
        self.assertEqual(campaign_lead.bounce_code, 'mailbox_full')
        self.assertEqual(campaign_lead.bounce_reason, 'Mailbox full')

    def test_email_webhook_does_not_bounce_finished_lead_without_message_id(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Finished lead webhook safety',
            status='ACTIVE',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='finished-webhook@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            status='FINISHED',
            last_sent_message_id='finished-mid-2',
        )

        response = self._post_webhook({'event': 'bounce', 'email': 'finished-webhook@acme.test'})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'FINISHED')

    def test_dashboard_analytics_isolates_data_by_tenant(self):
        org2 = Organization.objects.create(name='Other Corp')
        other_user = User.objects.create_user(
            email='other@othercorp.test',
            password='StrongPass123!',
            organization=org2,
            role='ADMIN',
        )
        other_campaign = Campaign.objects.create(
            organization=org2,
            name='Other Corp Campaign',
            status='ACTIVE',
        )
        other_lead = Lead.objects.create(
            organization=org2,
            email='otherlead@othercorp.test',
        )
        CampaignLead.objects.create(
            organization=org2,
            campaign=other_campaign,
            lead=other_lead,
            status='REPLIED',
        )

        # Acme user should see zero data (org2's data must not leak)
        response = self.client.get('/api/v1/analytics/dashboard/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['total_leads'], 0)
        self.assertEqual(response.data['active_campaigns'], 0)
        self.assertEqual(response.data['emails_sent'], 0)
        self.assertEqual(response.data['replied'], 0)
        self.assertEqual(response.data['campaign_stats'], [])

        # org2 user should only see their own data
        self.client.force_authenticate(other_user)
        response = self.client.get('/api/v1/analytics/dashboard/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['total_leads'], 1)
        self.assertEqual(response.data['active_campaigns'], 1)
        self.assertEqual(response.data['replied'], 1)

    def test_dashboard_analytics_requires_authentication(self):
        self.client.force_authenticate(user=None)
        response = self.client.get('/api/v1/analytics/dashboard/')
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_unsubscribe_get_shows_confirmation_without_updating_lead(self):
        lead = Lead.objects.create(
            organization=self.organization,
            email='unsubscribe@acme.test',
        )
        token = generate_unsubscribe_token(lead.id)

        response = self.client.get(f'/api/v1/unsubscribe/{lead.id}/{token}/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('Confirm unsubscribe', response.content.decode('utf-8'))
        self.assertIn('method="post"', response.content.decode('utf-8'))

        lead.refresh_from_db()
        self.assertFalse(lead.global_unsubscribe)

    def test_unsubscribe_post_marks_lead_unsubscribed(self):
        lead = Lead.objects.create(
            organization=self.organization,
            email='unsubscribe@acme.test',
        )
        token = generate_unsubscribe_token(lead.id)

        response = self.client.post(f'/api/v1/unsubscribe/{lead.id}/{token}/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('You have been unsubscribed', response.content.decode('utf-8'))

        lead.refresh_from_db()
        self.assertTrue(lead.global_unsubscribe)

    def test_unsubscribe_view_rejects_invalid_token(self):
        lead = Lead.objects.create(
            organization=self.organization,
            email='badtoken@acme.test',
        )
        response = self.client.get(f'/api/v1/unsubscribe/{lead.id}/invalidtoken/')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        lead.refresh_from_db()
        self.assertFalse(lead.global_unsubscribe)


    def test_one_click_unsubscribe_provider_payloads_are_idempotent(self):
        lead = Lead.objects.create(
            organization=self.organization, email='oneclick@acme.test',
        )
        url = f'/api/v1/unsubscribe/{lead.id}/{generate_unsubscribe_token(lead.id)}/'
        client = Client(enforce_csrf_checks=True)
        response = client.post(
            url, 'List-Unsubscribe=One-Click',
            content_type='application/x-www-form-urlencoded',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        lead.refresh_from_db()
        self.assertTrue(lead.global_unsubscribe)
        response = client.post(url, {'List-Unsubscribe': 'One-Click'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        lead.refresh_from_db()
        self.assertTrue(lead.global_unsubscribe)

    def test_one_click_unsubscribe_rejects_invalid_and_mismatched_tokens(self):
        lead = Lead.objects.create(
            organization=self.organization, email='target@acme.test',
        )
        other = Lead.objects.create(
            organization=self.organization, email='other@acme.test',
        )
        for token in ['invalidtoken', generate_unsubscribe_token(other.id)]:
            response = self.client.post(
                f'/api/v1/unsubscribe/{lead.id}/{token}/',
                {'List-Unsubscribe': 'One-Click'},
            )
            self.assertEqual(response.status_code, 400)
        lead.refresh_from_db()
        other.refresh_from_db()
        self.assertFalse(lead.global_unsubscribe)
        self.assertFalse(other.global_unsubscribe)

    def test_unsubscribe_head_and_unsupported_methods_do_not_mutate(self):
        lead = Lead.objects.create(
            organization=self.organization, email='methods@acme.test',
        )
        url = f'/api/v1/unsubscribe/{lead.id}/{generate_unsubscribe_token(lead.id)}/'
        self.assertEqual(self.client.head(url).status_code, 200)
        for method in ['PUT', 'PATCH', 'DELETE']:
            self.assertEqual(self.client.generic(method, url).status_code, 405)
        lead.refresh_from_db()
        self.assertFalse(lead.global_unsubscribe)

    def test_google_sequence_reuses_thread_and_rfc_headers(self):
        campaign, cl, first = self._create_tracking_campaign_lead(
            'Threaded Gmail', 'thread@acme.test', {},
        )
        second = SequenceStep.objects.create(
            organization=self.organization, campaign=campaign, step_order=2,
            channel_type='EMAIL', delay_minutes=0, template_subject='Different',
            template_body='Checking in',
        )
        with patch('campaigns.gmail_service._build_service') as build, patch(
            'campaigns.tasks.personalize_email',
            side_effect=[('Original', 'Hello'), ('Different', 'Checking in')],
        ):
            send = build.return_value.users.return_value.messages.return_value.send
            send.return_value.execute.side_effect = [
                {'id': 'one', 'threadId': 'thread'},
                {'id': 'two', 'threadId': 'thread'},
            ]
            send_email_step(cl.id, first.id)
            send_email_step(cl.id, second.id)
        cl.refresh_from_db()
        self.assertEqual(cl.sent_message_ids, ['one', 'two'])
        self.assertEqual(cl.last_sent_message_id, 'two')
        self.assertEqual(cl.gmail_thread_id, 'thread')
        original, followup = [call.kwargs['body'] for call in send.call_args_list]
        self.assertNotIn('threadId', original)
        self.assertEqual(followup['threadId'], 'thread')
        root = message_from_bytes(urlsafe_b64decode(original['raw']))
        reply = message_from_bytes(urlsafe_b64decode(followup['raw']))
        self.assertIsNone(root['In-Reply-To'])
        self.assertEqual(reply['Subject'], root['Subject'])
        self.assertEqual(reply['In-Reply-To'], root['Message-ID'])
        self.assertEqual(reply['References'], root['Message-ID'])

    def test_smtp_sequence_headers_and_legacy_history(self):
        campaign, cl, step = self._create_tracking_campaign_lead(
            'Threaded SMTP', 'smtp-thread@acme.test', {},
        )
        account = campaign.connected_account
        account.provider = 'CUSTOM'
        account.save(update_fields=['provider'])
        cl.last_sent_message_id = 'first@acme.test'
        cl.save(update_fields=['last_sent_message_id'])
        with patch('campaigns.mailbox_service._connect_smtp') as connect, patch(
            'campaigns.tasks.personalize_email', return_value=('Subject', 'Hello'),
        ):
            send_email_step(cl.id, step.id)
            raw = connect.return_value.sendmail.call_args.args[2]
            message = message_from_string(raw)
            self.assertEqual(message['In-Reply-To'], '<first@acme.test>')
            self.assertEqual(message['References'], '<first@acme.test>')
            cl.refresh_from_db()
            self.assertEqual(cl.sent_message_ids, ['first@acme.test', cl.last_sent_message_id])
            self.assertEqual(message['Message-ID'], f'<{cl.last_sent_message_id}>')
            send_smtp_email(
                account, cl.lead.email, 'Subject', 'Hello',
                unsubscribe_url='https://example.test/unsubscribe',
                references=['first@acme.test', '<second@acme.test>'],
            )
            third = message_from_string(connect.return_value.sendmail.call_args.args[2])
        self.assertEqual(third['In-Reply-To'], '<second@acme.test>')
        self.assertEqual(third['References'], '<first@acme.test> <second@acme.test>')
        self.assertEqual(third['List-Unsubscribe'], '<https://example.test/unsubscribe>')
        self.assertEqual(third['List-Unsubscribe-Post'], 'List-Unsubscribe=One-Click')

    def test_legacy_google_id_survives_failure_and_string_result(self):
        _, cl, step = self._create_tracking_campaign_lead(
            'Legacy Gmail', 'legacy-thread@acme.test', {},
        )
        cl.last_sent_message_id = 'old'
        cl.save(update_fields=['last_sent_message_id'])
        self._send_with_mocks(cl, step, RuntimeError('offline'))
        cl.refresh_from_db()
        self.assertEqual(cl.message_ids(), ['old'])
        # Advance past the 15-minute retry deferral before invoking the retry send.
        cl.next_execution_time = timezone.now() - timedelta(minutes=1)
        cl.save(update_fields=['next_execution_time'])
        self._send_with_mocks(cl, step, 'new')
        cl.refresh_from_db()
        self.assertEqual(cl.sent_message_ids, ['old', 'new'])
        self.assertEqual(cl.last_sent_message_id, 'new')

    @override_settings(ENABLE_AUTO_REPLY_DETECTION=True)
    def test_earlier_step_reply_reaches_condition_and_poller_once(self):
        cl, _, _ = self._create_reply_setting_case('Old reply', 'older@acme.test', True)
        cl.sent_message_ids = ['first', cl.last_sent_message_id]
        cl.save(update_fields=['sent_message_ids'])
        with patch('campaigns.tasks.check_for_replies', return_value={'first': 'yes'}) as check:
            self.assertTrue(_detect_reply_for_campaign_lead(cl))
            check.assert_called_once_with(cl.campaign.connected_account, cl.sent_message_ids, include_identity=True)
            self.assertEqual(poll_gmail_for_replies(), 'Detected 1 new replies.')
        cl.refresh_from_db()
        self.assertEqual(cl.status, 'REPLIED')
        self.assertIsNotNone(cl.last_replied_at)

    @override_settings(ENABLE_AUTO_REPLY_DETECTION=True)
    def test_shared_thread_matches_once_per_lead(self):
        cl, _, _ = self._create_reply_setting_case('Shared', 'shared@acme.test', True)
        cl.sent_message_ids = ['first', cl.last_sent_message_id]
        cl.save(update_fields=['sent_message_ids'])
        matches = {'first': 'same reply', cl.last_sent_message_id: 'same reply'}
        with patch('campaigns.tasks.check_for_replies', return_value=matches), patch(
            'campaigns.tasks._handle_detected_campaign_reply',
        ) as handle:
            poll_gmail_for_replies()
        handle.assert_called_once()

    def test_webhook_accepts_earlier_ids_only_for_matching_recipient(self):
        for event, expected in [('bounce', 'BOUNCED'), ('reply', 'REPLIED')]:
            with self.subTest(event=event):
                email = f'{event}-history@acme.test'
                cl, _, _ = self._create_reply_setting_case(f'History {event}', email, True)
                cl.status = 'FINISHED'
                cl.sent_message_ids = ['first@acme.test', cl.last_sent_message_id]
                cl.save(update_fields=['sent_message_ids', 'status'])
                payload = {'event': event, 'email': email, 'messageId': 'first'}
                self.assertEqual(self._post_webhook(payload).status_code, 200)
                cl.refresh_from_db()
                self.assertEqual(cl.status, 'FINISHED')
                payload['messageId'] = '<first@acme.test>'
                with patch('campaigns.tasks.notify_email_bounced'):
                    self.assertEqual(self._post_webhook(payload).status_code, 200)
                cl.refresh_from_db()
                self.assertEqual(cl.status, expected)

    def test_campaign_mime_unsubscribe_headers_for_gmail_and_smtp(self):
        account = MagicMock(email_address='sender@acme.test')
        url = 'https://example.test/api/v1/unsubscribe/123/signed-token/'
        for unsubscribe_url in [url, None]:
            with self.subTest(unsubscribe_url=unsubscribe_url):
                with patch('campaigns.gmail_service._build_service') as build:
                    send_gmail(account, 'recipient@acme.test', 'Subject', '<p>Hello</p>',
                               unsubscribe_url=unsubscribe_url)
                    send = build.return_value.users.return_value.messages.return_value.send
                    gmail_message = message_from_bytes(
                        urlsafe_b64decode(send.call_args.kwargs['body']['raw'])
                    )
                with patch('campaigns.mailbox_service._connect_smtp') as connect:
                    send_smtp_email(account, 'recipient@acme.test', 'Subject', '<p>Hello</p>',
                                    unsubscribe_url=unsubscribe_url)
                    smtp_message = message_from_string(
                        connect.return_value.sendmail.call_args.args[2]
                    )
                for message in [gmail_message, smtp_message]:
                    if unsubscribe_url:
                        self.assertEqual(message.get_all('List-Unsubscribe'), [f'<{url}>'])
                        self.assertEqual(message.get_all('List-Unsubscribe-Post'),
                                         ['List-Unsubscribe=One-Click'])
                    else:
                        self.assertIsNone(message.get('List-Unsubscribe'))
                        self.assertIsNone(message.get('List-Unsubscribe-Post'))

    def test_send_email_step_skips_unsubscribed_leads(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Unsubscribe skip test',
            status='ACTIVE',
        )
        email_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='Hi there',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='blocked@acme.test',
            global_unsubscribe=True,
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=email_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
        )

        send_email_step(campaign_lead.id, email_step.id)

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'FINISHED')
        self.assertIsNone(campaign_lead.current_step)
        self.assertIsNone(campaign_lead.next_execution_time)

    def test_send_email_step_uses_custom_smtp_account(self):
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='custom-mailbox@acme.test',
            provider='CUSTOM',
            smtp_host='smtp.acme.test',
            smtp_port=587,
            smtp_username='smtp-user',
            smtp_password='smtp-pass',
            smtp_use_tls=True,
            smtp_use_ssl=False,
            imap_host='imap.acme.test',
            imap_port=993,
            imap_username='imap-user',
            imap_password='imap-pass',
            imap_use_ssl=True,
        )
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Custom SMTP flow',
            status='ACTIVE',
            connected_account=account,
        )
        email_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='Hi there',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='custom-recipient@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=email_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
        )

        with patch('campaigns.tasks.send_smtp_email', return_value='smtp-msg-1') as mocked_send:
            send_email_step(campaign_lead.id, email_step.id)

        campaign_lead.refresh_from_db()
        self.assertEqual(campaign_lead.last_sent_message_id, 'smtp-msg-1')
        self.assertEqual(campaign_lead.status, 'FINISHED')
        mocked_send.assert_called_once()

    def test_send_email_step_sets_campaign_last_sent_at(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Send timestamp flow',
            status='ACTIVE',
        )
        email_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='Hi there',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='timestamp-recipient@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=email_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
        )

        send_email_step(campaign_lead.id, email_step.id)

        campaign.refresh_from_db()
        self.assertIsNotNone(campaign.last_sent_at)

    def test_send_email_step_sets_last_sent_at_for_google_send(self):
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='gmail-sender@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Gmail timestamp flow',
            status='ACTIVE',
            connected_account=account,
        )
        email_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='Hi there',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='gmail-recipient@acme.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=email_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
        )

        with patch('campaigns.tasks.send_gmail', return_value='google-msg-1') as mocked_send:
            send_email_step(campaign_lead.id, email_step.id)

        campaign_lead.refresh_from_db()
        campaign.refresh_from_db()
        self.assertEqual(campaign_lead.last_sent_message_id, 'google-msg-1')
        self.assertIsNotNone(campaign.last_sent_at)
        mocked_send.assert_called_once()

    def test_send_email_step_skips_blocked_domain_leads(self):
        blocked = BlockedDomain.objects.create(
            organization=self.organization,
            domain='blocked.test',
        )
        # Simulate a legacy row that predates model normalization.
        BlockedDomain.objects.filter(pk=blocked.pk).update(domain='BLOCKED.Test')
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender@acme.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Blocked domain skip test',
            status='ACTIVE',
            connected_account=account,
        )
        email_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='Hi there',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email='lead@sub.blocked.test',
        )
        campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=email_step,
            status='ACTIVE',
            next_execution_time=timezone.now() - timedelta(minutes=1),
        )

        with patch('campaigns.tasks.send_gmail') as mocked_send:
            send_email_step(campaign_lead.id, email_step.id)

        campaign_lead.refresh_from_db()
        campaign.refresh_from_db()
        self.assertEqual(campaign_lead.status, 'SKIPPED')
        self.assertIsNone(campaign_lead.current_step)
        self.assertIsNone(campaign_lead.next_execution_time)
        self.assertEqual(campaign.status, 'COMPLETED')
        mocked_send.assert_not_called()


    @override_settings(
        GOOGLE_CLIENT_ID='test-google-client-id',
        GOOGLE_CLIENT_SECRET='test-google-client-secret',
        GOOGLE_REDIRECT_URI='https://example.test/api/v1/auth/google/callback',
        GOOGLE_SCOPES=['https://www.googleapis.com/auth/gmail.send'],
    )
    def test_open_click_and_reply_events_queue_outgoing_webhooks(self):
        _, open_lead, _ = self._create_tracking_campaign_lead(
            'Webhook open event',
            'webhook-open-event@recipient.test',
            {'track_opens': True},
            channel_type='CONDITION_OPEN',
        )
        _, click_lead, _ = self._create_tracking_campaign_lead(
            'Webhook click event',
            'webhook-click-event@recipient.test',
            {'track_clicks': True},
            channel_type='CONDITION_CLICK',
        )
        reply_lead, _, _ = self._create_reply_setting_case(
            'Webhook reply event',
            'webhook-reply-event@acme.test',
            True,
        )

        with patch('campaigns.tasks.dispatch_outgoing_webhook.delay') as dispatch:
            with self.captureOnCommitCallbacks(execute=True):
                open_response = self._post_webhook({
                    'event': 'open',
                    'email': 'webhook-open-event@recipient.test',
                })
                click_response = self._post_webhook({
                    'event': 'click',
                    'email': 'webhook-click-event@recipient.test',
                })
                reply_response = self._post_webhook({
                    'event': 'reply',
                    'email': 'webhook-reply-event@acme.test',
                    'message_id': reply_lead.last_sent_message_id,
                })

        self.assertEqual(open_response.status_code, status.HTTP_200_OK)
        self.assertEqual(click_response.status_code, status.HTTP_200_OK)
        self.assertEqual(reply_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [call.args[1] for call in dispatch.call_args_list],
            ['email.opened', 'email.clicked', 'lead.replied'],
        )

    def test_duplicate_reply_does_not_queue_duplicate_outgoing_webhooks(self):
        campaign_lead, _, _ = self._create_reply_setting_case(
            'Webhook duplicate reply',
            'webhook-duplicate-reply@acme.test',
            True,
        )

        with patch('campaigns.tasks.dispatch_outgoing_webhook.delay') as dispatch:
            with self.captureOnCommitCallbacks(execute=True):
                for _ in range(2):
                    response = self._post_webhook({
                        'event': 'reply',
                        'email': 'webhook-duplicate-reply@acme.test',
                        'message_id': campaign_lead.last_sent_message_id,
                    })
                    self.assertEqual(response.status_code, status.HTTP_200_OK)

        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.args[1], 'lead.replied')

@override_settings(AUTH_RATE_LIMIT_PER_MINUTE=0)
class GoogleOAuthStateTests(APITestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name='OAuth Org')
        self.user = User.objects.create_user(
            email='oauth-owner@acme.test',
            password='StrongPass123!',
            organization=self.organization,
            role='ADMIN',
        )
        self.client.force_authenticate(self.user)

    def test_login_decode_failure_omits_sensitive_details(self):
        self.client.force_authenticate(user=None)
        token = 'private-query-jwt'
        error = ValueError('private-decode-failure')
        with patch('rest_framework_simplejwt.tokens.AccessToken', side_effect=error) as decode, \
                self.assertLogs('campaigns.google_auth_views', level='ERROR') as logs:
            response = self.client.get('/api/v1/auth/google/login', {'token': token})
        decode.assert_called_once_with(token)
        self.assertEqual(response.status_code, 302)
        self.assertIn('google_auth=error', response['Location'])
        self.assertIn('reason=not_logged_in', response['Location'])
        assert_safe_oauth_log(self, logs, 'decode token', 'ValueError', token, str(error))

    def test_login_view_signs_oauth_state(self):
        response = self.client.get(
            '/api/v1/auth/google/login',
            {'frontend_origin': 'https://app.example.test'},
        )

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        redirect_url = response['Location']
        parsed = urlparse(redirect_url)
        params = parse_qs(parsed.query)
        state = params['state'][0]

        state_data = signing.loads(
            state,
            salt='leadorbit-google-oauth-state',
            max_age=600,
        )
        self.assertEqual(state_data['user_id'], str(self.user.id))
        self.assertEqual(state_data['org_id'], str(self.organization.id))
        self.assertEqual(state_data['frontend_origin'], 'https://app.example.test')

    def test_callback_rejects_tampered_state_and_accepts_signed_state(self):
        with patch('campaigns.google_auth_views.requests.post') as mock_post, patch(
            'campaigns.google_auth_views.requests.get'
        ) as mock_get:
            mock_post.return_value.status_code = 200
            mock_post.return_value.json.return_value = {
                'access_token': 'access-token',
                'refresh_token': 'refresh-token',
                'expires_in': 3600,
            }
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {'email': 'sender@example.test'}

            signed_state = signing.dumps(
                {
                    'user_id': str(self.user.id),
                    'org_id': str(self.organization.id),
                    'frontend_origin': 'https://app.example.test',
                },
                salt='leadorbit-google-oauth-state',
            )
            response = self.client.get(
                '/api/v1/auth/google/callback',
                {'code': 'authorization-code', 'state': signed_state},
            )

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertIn('google_auth=connected', response['Location'])
        account = ConnectedEmailAccount.objects.get(
            organization=self.organization,
            connected_by=self.user,
            provider='GOOGLE',
            email_address='sender@example.test',
        )
        self.assertTrue(account.warmup_enabled)
        self.assertEqual(account.warmup_day, 1)
        self.assertEqual(account.daily_send_limit, 10)

        tampered_state = signed_state[:-1] + ('x' if signed_state[-1] != 'x' else 'y')
        response = self.client.get(
            '/api/v1/auth/google/callback',
            {'code': 'authorization-code', 'state': tampered_state},
        )

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertIn('google_auth=error', response['Location'])
        self.assertIn('reason=no_user', response['Location'])


class MultiTenantQueueAndRateLimitTests(APITestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def test_route_task_prioritizes_manual_over_bulk(self):
        from backend.celery import route_task

        self.assertEqual(
            route_task('campaigns.tasks.send_email_step', [], {'is_manual': True}, {}),
            {'queue': 'fast', 'routing_key': 'fast'},
        )
        self.assertEqual(
            route_task('campaigns.tasks.send_email_step', [], {'priority': 'fast'}, {}),
            {'queue': 'fast', 'routing_key': 'fast'},
        )
        self.assertEqual(
            route_task('campaigns.tasks.send_email_step', [], {}, {}),
            {'queue': 'bulk', 'routing_key': 'bulk'},
        )
        self.assertEqual(
            route_task('campaigns.tasks.process_active_leads', [], {}, {}),
            {'queue': 'bulk', 'routing_key': 'bulk'},
        )

    def test_org_rate_limit_defers_when_redis_is_unavailable(self):
        from redis.exceptions import TimeoutError
        from campaigns.tasks import _check_org_email_rate_limit

        with patch('campaigns.tasks.increment_window_counter', side_effect=TimeoutError):
            self.assertFalse(_check_org_email_rate_limit(101))

    def test_org_rate_limit_isolates_tenants(self):
        from django.test import override_settings
        from campaigns.tasks import _check_org_email_rate_limit

        with override_settings(ORG_EMAIL_RATE_LIMIT=2, ORG_EMAIL_RATE_WINDOW_SECONDS=60):
            # Tenant A hits its limit of 2
            self.assertTrue(_check_org_email_rate_limit(101))
            self.assertTrue(_check_org_email_rate_limit(101))
            self.assertFalse(_check_org_email_rate_limit(101))

            # Tenant B is unaffected
            self.assertTrue(_check_org_email_rate_limit(202))
            self.assertTrue(_check_org_email_rate_limit(202))



class ReplyAnalyzerTests(APITestCase):
    def setUp(self):
        from tenants.models import Organization
        from leads.models import Lead
        from campaigns.models import Campaign, CampaignLead
        self.org = Organization.objects.create(name='Reply Org')
        self.lead = Lead.objects.create(organization=self.org, email='reply@example.com', first_name='Sam')
        self.campaign = Campaign.objects.create(organization=self.org, name='Reply Camp', status='ACTIVE')
        self.clead = CampaignLead.objects.create(organization=self.org, campaign=self.campaign, lead=self.lead)

    def test_classify_reply_fallback_categories(self):
        import os
        from unittest.mock import patch
        from campaigns.ai import classify_reply
        with patch.dict(os.environ, {'GEMINI_API_KEY': ''}, clear=False):
            self.assertEqual(classify_reply('Please unsubscribe me from this list.'), 'UNSUBSCRIBE')
            self.assertEqual(classify_reply('Yes, tell me more.\n\n> Click here to unsubscribe.'), 'INTERESTED')
            self.assertEqual(classify_reply('I booked a meeting on your calendar.'), 'MEETING_BOOKED')
            self.assertEqual(classify_reply('Not interested in a meeting, thanks.'), 'NOT_INTERESTED')
            self.assertEqual(classify_reply('Sounds great, tell me more about your password manager.'), 'INTERESTED')
            self.assertEqual(classify_reply("I'll pass, thanks."), 'NOT_INTERESTED')

    def test_handle_detected_reply_persists_classification_and_unsubscribes(self):
        from unittest.mock import patch
        from campaigns.tasks import _handle_detected_campaign_reply
        with patch('campaigns.tasks.analyze_reply', return_value={'category': 'UNSUBSCRIBE'}) as analyze:
            _handle_detected_campaign_reply(self.clead, reply_text='Please unsubscribe me immediately.')
        analyze.assert_called_once_with(
            'Please unsubscribe me immediately.', self.clead.organization, fallback_on_unavailable=True,
        )
        self.clead.refresh_from_db()
        self.lead.refresh_from_db()
        self.assertEqual(self.clead.reply_classification, 'UNSUBSCRIBE')
        self.assertTrue(self.lead.global_unsubscribe)

class ConnectedAccountTestConnectionTests(APITestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        from tenants.models import Organization
        User = get_user_model()
        self.org = Organization.objects.create(name='SMTP Org')
        self.user = User.objects.create_user(
            email='smtp@example.com',
            password='password123',
            organization=self.org,
            role='MANAGER',
        )
        self.member = User.objects.create_user(
            email='member-smtp@example.com',
            password='password123',
            organization=self.org,
            role='MEMBER',
        )
        self.client.force_authenticate(user=self.user)

    @patch('campaigns.mailbox_service._connect_imap')
    @patch('campaigns.mailbox_service._connect_smtp')
    def test_connection_rejects_non_object_payloads(self, smtp, imap):
        for body in NON_OBJECT_JSON:
            with self.subTest(body=body):
                response = self.client.post(
                    '/api/v1/connected-accounts/test-connection/', body, content_type='application/json',
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {'ok': False, 'detail': 'Request body must be a JSON object.'})
        smtp.assert_not_called()
        imap.assert_not_called()

    @patch('campaigns.views._validate_public_mail_host')
    @patch('campaigns.mailbox_service._connect_smtp')
    def test_connection_accepts_supported_payload_formats(self, smtp, validate):
        url = '/api/v1/connected-accounts/test-connection/'
        for options in supported_bodies({'smtp_host': 'smtp.example.test'}):
            with self.subTest(encoding=options.get('format', 'form')):
                response = self.client.post(url, **options)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {'ok': True, 'smtp': 'connected', 'imap': 'skipped'})
        self.assertEqual(smtp.call_count, 3)
        self.assertEqual(validate.call_count, 3)

    def test_member_forbidden_on_test_connection(self):
        self.client.force_authenticate(user=self.member)
        res = self.client.post(
            '/api/v1/connected-accounts/test-connection/',
            {'smtp_host': 'smtp.example.com'},
            format='json',
        )
        self.assertEqual(res.status_code, 403)

    def test_ssrf_hosts_rejected(self):
        for unsafe_host in ('127.0.0.1', '169.254.169.254', 'localhost'):
            res = self.client.post(
                '/api/v1/connected-accounts/test-connection/',
                {'smtp_host': unsafe_host},
                format='json',
            )
            self.assertEqual(res.status_code, 400)
            self.assertFalse(res.data['ok'])

    def test_connection_success_and_sanitized_failure(self):
        from unittest.mock import MagicMock, patch

        mock_smtp = MagicMock()
        mock_imap = MagicMock()
        with patch('campaigns.views._validate_public_mail_host', return_value=None), \
             patch('campaigns.mailbox_service._connect_smtp', return_value=mock_smtp), \
             patch('campaigns.mailbox_service._connect_imap', return_value=mock_imap):
            res = self.client.post(
                '/api/v1/connected-accounts/test-connection/',
                {
                    'smtp_host': 'smtp.example.com',
                    'smtp_port': 587,
                    'smtp_username': 'user@example.com',
                    'smtp_password': 'secret',
                    'imap_host': 'imap.example.com',
                    'imap_port': 993,
                    'imap_username': 'user@example.com',
                    'imap_password': 'secret',
                },
                format='json',
            )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data['ok'])
        self.assertEqual(res.data['smtp'], 'connected')
        self.assertEqual(res.data['imap'], 'connected')

        with patch('campaigns.views._validate_public_mail_host', return_value=None), \
             patch('campaigns.mailbox_service._connect_smtp', side_effect=RuntimeError('secret internal banner')):
            fail_res = self.client.post(
                '/api/v1/connected-accounts/test-connection/',
                {'smtp_host': 'smtp.example.com'},
                format='json',
            )
        self.assertEqual(fail_res.status_code, 400)
        self.assertFalse(fail_res.data['ok'])
        self.assertNotIn('secret internal banner', fail_res.data['detail'])


    @patch('campaigns.mailbox_service._connect_imap')
    @patch('campaigns.mailbox_service._connect_smtp')
    def test_invalid_port_values_rejected(self, smtp, imap):
        invalid_payloads = [
            {'smtp_port': 0},
            {'imap_port': 0},
            {'smtp_port': ''},
            {'imap_port': ''},
            {'smtp_port': False},
            {'smtp_port': True},
            {'imap_port': False},
            {'imap_port': True},
            {'smtp_port': 65536},
            {'imap_port': -1},
        ]
        for override in invalid_payloads:
            with self.subTest(override=override):
                res = self.client.post(
                    '/api/v1/connected-accounts/test-connection/',
                    {'smtp_host': 'smtp.example.com', **override},
                    format='json',
                )
                self.assertEqual(res.status_code, 400)
                self.assertFalse(res.data['ok'])
                self.assertEqual(res.data['detail'], 'Ports must be between 1 and 65535.')
        smtp.assert_not_called()
        imap.assert_not_called()

    @patch('campaigns.views._validate_public_mail_host', return_value=None)
    @patch('campaigns.mailbox_service._connect_smtp')
    def test_none_ports_default_to_standard_values(self, smtp, validate):
        res = self.client.post(
            '/api/v1/connected-accounts/test-connection/',
            {'smtp_host': 'smtp.example.com', 'smtp_port': None, 'imap_port': None},
            format='json',
        )
        self.assertEqual(res.status_code, 200)
        account_stub = smtp.call_args[0][0]
        self.assertEqual(account_stub.smtp_port, 587)
        self.assertEqual(account_stub.imap_port, 993)


class DashboardAnalyticsTimeSeriesTests(APITestCase):
    ENDPOINT = '/api/v1/analytics/dashboard/'
    FIXED_NOW = datetime(2026, 6, 15, 18, 30, 0, tzinfo=dt_timezone.utc)

    def setUp(self):
        self.organization = Organization.objects.create(name='Analytics Org')
        self.user = User.objects.create_user(
            email='analytics@acme.test',
            password='StrongPass123!',
            organization=self.organization,
            role=User.ROLE_ADMIN,
            is_email_verified=True,
        )
        self.campaign = Campaign.objects.create(
            organization=self.organization,
            name='Analytics Campaign',
            status='ACTIVE',
        )
        self._lead_counter = 0
        self.client.force_authenticate(self.user)

    def _create_campaign_lead(
        self,
        *,
        organization=None,
        campaign=None,
        status_value='ACTIVE',
        created_at=None,
        last_opened_at=None,
        last_replied_at=None,
    ):
        org = organization or self.organization
        camp = campaign or self.campaign
        self._lead_counter += 1
        lead = Lead.objects.create(
            organization=org,
            email=f'lead-{self._lead_counter}@acme.test',
        )
        cl = CampaignLead.objects.create(
            organization=org,
            campaign=camp,
            lead=lead,
            status=status_value,
            last_opened_at=last_opened_at,
            last_replied_at=last_replied_at,
            # Mirrors migration 0024, which backfills REPLIED rows.
            last_human_reply_at=last_replied_at if status_value == 'REPLIED' else None,
        )
        if created_at is not None:
            CampaignLead.objects.filter(pk=cl.pk).update(created_at=created_at)
            cl.refresh_from_db()
        return cl

    def test_older_enrollment_with_recent_open_appears_in_opened_series(self):
        old_enrollment = self.FIXED_NOW - timedelta(days=45)
        recent_open = datetime(2026, 6, 13, 9, 15, 0, tzinfo=dt_timezone.utc)
        self._create_campaign_lead(
            status_value='ACTIVE',
            created_at=old_enrollment,
            last_opened_at=recent_open,
        )

        with patch('django.utils.timezone.now', return_value=self.FIXED_NOW):
            response = self.client.get(f'{self.ENDPOINT}?days=7')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ts = response.data['time_series']
        self.assertEqual(len(ts['labels']), 7)
        open_idx = ts['labels'].index('2026-06-13')
        expected_opened = [0] * 7
        expected_opened[open_idx] = 1
        self.assertEqual(ts['opened'], expected_opened)
        self.assertEqual(ts['sent'], [0] * 7)
        self.assertEqual(ts['replied'], [0] * 7)

    def test_older_enrollment_with_recent_reply_appears_in_replied_series(self):
        old_enrollment = self.FIXED_NOW - timedelta(days=60)
        recent_reply = datetime(2026, 6, 14, 22, 45, 0, tzinfo=dt_timezone.utc)
        self._create_campaign_lead(
            status_value='REPLIED',
            created_at=old_enrollment,
            last_replied_at=recent_reply,
        )

        with patch('django.utils.timezone.now', return_value=self.FIXED_NOW):
            response = self.client.get(f'{self.ENDPOINT}?days=7')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ts = response.data['time_series']
        reply_idx = ts['labels'].index('2026-06-14')
        expected_replied = [0] * 7
        expected_replied[reply_idx] = 1
        self.assertEqual(ts['replied'], expected_replied)
        self.assertEqual(ts['sent'], [0] * 7)
        self.assertEqual(ts['opened'], [0] * 7)

    def test_events_before_window_start_are_excluded(self):
        # For days=7 on 2026-06-15, window_start is 2026-06-09 00:00:00 UTC.
        before_window = datetime(2026, 6, 8, 23, 59, 59, tzinfo=dt_timezone.utc)
        self._create_campaign_lead(
            status_value='ACTIVE',
            created_at=self.FIXED_NOW - timedelta(days=30),
            last_opened_at=before_window,
        )
        self._create_campaign_lead(
            status_value='REPLIED',
            created_at=self.FIXED_NOW - timedelta(days=30),
            last_replied_at=before_window,
        )

        with patch('django.utils.timezone.now', return_value=self.FIXED_NOW):
            response = self.client.get(f'{self.ENDPOINT}?days=7')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ts = response.data['time_series']
        self.assertEqual(ts['sent'], [0] * 7)
        self.assertEqual(ts['opened'], [0] * 7)
        self.assertEqual(ts['replied'], [0] * 7)

    def test_oldest_calendar_day_early_morning_event_is_included(self):
        # FIXED_NOW is 18:30 UTC; oldest day for days=7 is 2026-06-09.
        # Events at 00:05 / 01:00 UTC are earlier than 18:30 but on the oldest calendar day.
        oldest_day_open = datetime(2026, 6, 9, 0, 5, 0, tzinfo=dt_timezone.utc)
        oldest_day_reply = datetime(2026, 6, 9, 1, 0, 0, tzinfo=dt_timezone.utc)
        oldest_day_sent = datetime(2026, 6, 9, 2, 0, 0, tzinfo=dt_timezone.utc)

        self._create_campaign_lead(
            status_value='ACTIVE',
            created_at=self.FIXED_NOW - timedelta(days=20),
            last_opened_at=oldest_day_open,
        )
        self._create_campaign_lead(
            status_value='REPLIED',
            created_at=oldest_day_sent,
            last_replied_at=oldest_day_reply,
        )

        with patch('django.utils.timezone.now', return_value=self.FIXED_NOW):
            with timezone.override('America/New_York'):
                response = self.client.get(f'{self.ENDPOINT}?days=7')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ts = response.data['time_series']
        self.assertEqual(ts['labels'][0], '2026-06-09')
        self.assertEqual(ts['opened'][0], 1)
        self.assertEqual(ts['replied'][0], 1)
        self.assertEqual(ts['sent'][0], 1)

    def test_time_series_isolates_events_by_tenant(self):
        other_org = Organization.objects.create(name='Other Analytics Org')
        other_campaign = Campaign.objects.create(
            organization=other_org,
            name='Other Campaign',
            status='ACTIVE',
        )
        inside_window = datetime(2026, 6, 14, 12, 0, 0, tzinfo=dt_timezone.utc)
        self._create_campaign_lead(
            organization=other_org,
            campaign=other_campaign,
            status_value='REPLIED',
            created_at=inside_window,
            last_opened_at=inside_window,
            last_replied_at=inside_window,
        )

        with patch('django.utils.timezone.now', return_value=self.FIXED_NOW):
            response = self.client.get(f'{self.ENDPOINT}?days=7')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ts = response.data['time_series']
        self.assertEqual(ts['sent'], [0] * 7)
        self.assertEqual(ts['opened'], [0] * 7)
        self.assertEqual(ts['replied'], [0] * 7)

    def test_days_clamping_and_single_day_window(self):
        today_early = datetime.combine(
            self.FIXED_NOW.date(),
            time(0, 10, 0),
            tzinfo=dt_timezone.utc,
        )
        yesterday_late = datetime(2026, 6, 14, 23, 59, 59, tzinfo=dt_timezone.utc)

        self._create_campaign_lead(
            status_value='ACTIVE',
            created_at=self.FIXED_NOW - timedelta(days=10),
            last_opened_at=today_early,
        )
        self._create_campaign_lead(
            status_value='ACTIVE',
            created_at=self.FIXED_NOW - timedelta(days=10),
            last_opened_at=yesterday_late,
        )

        with patch('django.utils.timezone.now', return_value=self.FIXED_NOW):
            for param in ('1', '0', '-5'):
                res = self.client.get(f'{self.ENDPOINT}?days={param}')
                self.assertEqual(res.status_code, status.HTTP_200_OK)
                ts = res.data['time_series']
                self.assertEqual(ts['labels'], ['2026-06-15'])
                self.assertEqual(ts['opened'], [1])

            for param in ('365', '999'):
                res = self.client.get(f'{self.ENDPOINT}?days={param}')
                self.assertEqual(res.status_code, status.HTTP_200_OK)
                self.assertEqual(len(res.data['time_series']['labels']), 365)

            invalid_res = self.client.get(f'{self.ENDPOINT}?days=invalid')
            self.assertEqual(invalid_res.status_code, status.HTTP_200_OK)
            self.assertEqual(len(invalid_res.data['time_series']['labels']), 30)

    def test_opened_and_replied_use_independent_timestamps(self):
        open_dt = datetime(2026, 6, 11, 10, 0, 0, tzinfo=dt_timezone.utc)
        reply_dt = datetime(2026, 6, 14, 16, 0, 0, tzinfo=dt_timezone.utc)

        # Single CampaignLead opened on June 11 and replied on June 14.
        self._create_campaign_lead(
            status_value='REPLIED',
            created_at=self.FIXED_NOW - timedelta(days=30),
            last_opened_at=open_dt,
            last_replied_at=reply_dt,
        )

        with patch('django.utils.timezone.now', return_value=self.FIXED_NOW):
            response = self.client.get(f'{self.ENDPOINT}?days=7')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ts = response.data['time_series']
        open_idx = ts['labels'].index('2026-06-11')
        reply_idx = ts['labels'].index('2026-06-14')

        expected_opened = [0] * 7
        expected_opened[open_idx] = 1
        expected_replied = [0] * 7
        expected_replied[reply_idx] = 1

        self.assertEqual(ts['opened'], expected_opened)
        self.assertEqual(ts['replied'], expected_replied)


class ProcessNowSecurityAndIsolationTests(APITestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        from tenants.models import Organization
        from leads.models import Lead
        from campaigns.models import Campaign, CampaignLead, SequenceStep

        User = get_user_model()
        self.org = Organization.objects.create(name='Org A')
        self.other_org = Organization.objects.create(name='Org B')
        self.manager = User.objects.create_user(
            email='manager@orga.test',
            password='password123',
            organization=self.org,
            role='MANAGER',
        )
        self.member = User.objects.create_user(
            email='member@orga.test',
            password='password123',
            organization=self.org,
            role='MEMBER',
        )
        self.campaign_a = Campaign.objects.create(organization=self.org, name='Camp A', status='ACTIVE')
        self.campaign_b = Campaign.objects.create(organization=self.org, name='Camp B', status='ACTIVE')
        self.draft_camp = Campaign.objects.create(organization=self.org, name='Draft', status='DRAFT')
        self.other_camp = Campaign.objects.create(organization=self.other_org, name='Other Camp', status='ACTIVE')

        for camp, email in (
            (self.campaign_a, 'a@test.com'),
            (self.campaign_b, 'b@test.com'),
            (self.other_camp, 'o@test.com'),
        ):
            SequenceStep.objects.create(
                organization=camp.organization,
                campaign=camp,
                step_order=1,
                channel_type='EMAIL',
                delay_minutes=0,
                template_subject='Hi',
                template_body='Body',
            )
            lead = Lead.objects.create(organization=camp.organization, email=email)
            CampaignLead.objects.create(organization=camp.organization, campaign=camp, lead=lead)

    def test_member_forbidden_on_process_now(self):
        self.client.force_authenticate(user=self.member)
        res = self.client.post(f'/api/v1/campaigns/{self.campaign_a.id}/process_now/')
        self.assertEqual(res.status_code, 403)

    def test_non_active_campaign_returns_400(self):
        self.client.force_authenticate(user=self.manager)
        res = self.client.post(f'/api/v1/campaigns/{self.draft_camp.id}/process_now/')
        self.assertEqual(res.status_code, 400)

    def test_process_now_scoped_to_target_campaign_only(self):
        from unittest.mock import patch
        self.client.force_authenticate(user=self.manager)
        with patch('campaigns.tasks.send_email_step.delay') as mocked_delay:
            res = self.client.post(f'/api/v1/campaigns/{self.campaign_a.id}/process_now/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['processed_leads'], 1)
        self.assertEqual(mocked_delay.call_count, 1)


class SendEmailStepStateAndDueGuardsTests(APITestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name='Guard Org')
        self.user = User.objects.create_user(
            email='guard-owner@acme.test',
            password='password123',
            organization=self.organization,
            role='ADMIN',
        )
        self.account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender@guard.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )

    def _make_lead(
        self,
        email,
        *,
        campaign_status='ACTIVE',
        lead_status='ACTIVE',
        next_execution_time=None,
        ooo_resume_at=None,
    ):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name=f'Campaign {email}',
            status=campaign_status,
            connected_account=self.account,
        )
        step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hello',
            template_body='Body',
        )
        lead = Lead.objects.create(organization=self.organization, email=email)
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=step,
            status=lead_status,
            next_execution_time=next_execution_time,
            ooo_resume_at=ooo_resume_at,
        )
        return campaign, clead, step

    def test_paused_campaign_skips_send_and_preserves_state(self):
        due_at = timezone.now() - timedelta(minutes=2)
        _, clead, step = self._make_lead(
            'paused-camp@guard.test',
            campaign_status='PAUSED',
            lead_status='ACTIVE',
            next_execution_time=due_at,
        )
        with patch('campaigns.tasks.send_gmail') as send_email:
            send_email_step(clead.id, step.id)

        send_email.assert_not_called()
        clead.refresh_from_db()
        self.assertEqual(clead.status, 'ACTIVE')
        self.assertEqual(clead.next_execution_time, due_at)

    def test_ooo_paused_lead_skips_send_and_preserves_ooo_fields(self):
        resume_at = timezone.now() + timedelta(days=7)
        _, clead, step = self._make_lead(
            'ooo-lead@guard.test',
            campaign_status='ACTIVE',
            lead_status='PAUSED',
            next_execution_time=resume_at,
            ooo_resume_at=resume_at,
        )
        with patch('campaigns.tasks.send_gmail') as send_email:
            send_email_step(clead.id, step.id)

        send_email.assert_not_called()
        clead.refresh_from_db()
        self.assertEqual(clead.status, 'PAUSED')
        self.assertEqual(clead.next_execution_time, resume_at)
        self.assertEqual(clead.ooo_resume_at, resume_at)

    def test_terminal_lead_statuses_skip_send_and_preserve_state(self):
        due_at = timezone.now() - timedelta(minutes=5)
        for terminal_status in ('REPLIED', 'BOUNCED', 'SKIPPED', 'FINISHED'):
            with self.subTest(status=terminal_status):
                _, clead, step = self._make_lead(
                    f'{terminal_status.lower()}@guard.test',
                    campaign_status='ACTIVE',
                    lead_status=terminal_status,
                    next_execution_time=due_at,
                )
                with patch('campaigns.tasks.send_gmail') as send_email:
                    send_email_step(clead.id, step.id)

                send_email.assert_not_called()
                clead.refresh_from_db()
                self.assertEqual(clead.status, terminal_status)
                self.assertEqual(clead.next_execution_time, due_at)

    def test_future_next_execution_time_skips_scheduled_send_but_allows_manual(self):
        future_at = timezone.now() + timedelta(minutes=30)
        _, clead, step = self._make_lead(
            'future@guard.test',
            campaign_status='ACTIVE',
            lead_status='ACTIVE',
            next_execution_time=future_at,
        )
        with patch('campaigns.tasks.send_gmail', return_value='msg-manual') as send_email:
            send_email_step(clead.id, step.id)
            send_email.assert_not_called()
            clead.refresh_from_db()
            self.assertEqual(clead.status, 'ACTIVE')
            self.assertEqual(clead.next_execution_time, future_at)

            send_email_step(clead.id, step.id, is_manual=True)
            send_email.assert_called_once()


class NativeOpenTrackingTests(APITestCase):
    def setUp(self):
        from tenants.models import Organization
        from leads.models import Lead
        from campaigns.models import Campaign, CampaignLead, SequenceStep

        self.org = Organization.objects.create(
            name='Open Org',
            custom_tracking_domain='track.openorg.test',
            custom_tracking_domain_verified=True,
        )
        self.other_org = Organization.objects.create(
            name='Other Open Org',
            custom_tracking_domain='track.other.test',
            custom_tracking_domain_verified=True,
        )
        self.lead = Lead.objects.create(organization=self.org, email='open@example.com')
        self.campaign = Campaign.objects.create(
            organization=self.org,
            name='Open Camp',
            status='ACTIVE',
            settings={'track_opens': True},
        )
        self.step = SequenceStep.objects.create(
            organization=self.org,
            campaign=self.campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Hi',
            template_body='Hello world',
        )
        self.clead = CampaignLead.objects.create(
            organization=self.org,
            campaign=self.campaign,
            lead=self.lead,
            current_step=self.step,
        )

    def test_open_token_roundtrip_and_invalid(self):
        from campaigns.utils import generate_open_token, read_open_token
        token = generate_open_token(self.clead.id, self.step.id)
        self.assertEqual(read_open_token(token), (str(self.clead.id), str(self.step.id)))
        self.assertIsNone(read_open_token('tampered-token'))

    def test_pixel_injection_respects_track_opens_and_custom_domain(self):
        from campaigns.tasks import inject_open_tracking_pixel
        html = '<html><body><p>Hello</p></body></html>'
        injected = inject_open_tracking_pixel(html, self.clead.id, self.step.id, organization=self.org)
        self.assertIn('https://track.openorg.test/api/v1/opens/track/?t=', injected)
        self.assertIn('width="1" height="1"', injected)

    def test_open_tracking_endpoint_gif_and_recording(self):
        from campaigns.utils import generate_open_token
        token = generate_open_token(self.clead.id, self.step.id)
        res = self.client.get(f'/api/v1/opens/track/?t={token}')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'image/gif')
        self.assertEqual(res['Cache-Control'], 'no-store, no-cache, must-revalidate, private')
        self.assertTrue(res.content.startswith(b'GIF89a'))

        self.clead.refresh_from_db()
        self.campaign.refresh_from_db()
        self.assertIsNotNone(self.clead.last_opened_at)
        self.assertEqual(self.campaign.open_count, 1)

    def test_open_count_counts_each_campaign_lead_once(self):
        from campaigns.utils import generate_open_token

        other = CampaignLead.objects.create(
            organization=self.org,
            campaign=self.campaign,
            lead=Lead.objects.create(organization=self.org, email='other@example.com'),
            current_step=self.step,
        )
        for lead, expected in ((self.clead, 1), (self.clead, 1), (other, 2)):
            token = generate_open_token(lead.id, self.step.id)
            response = self.client.get('/api/v1/opens/track/', {'t': token})
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.campaign.refresh_from_db()
            self.assertEqual(self.campaign.open_count, expected)

    def test_open_tracking_custom_domain_tenant_isolation(self):
        from campaigns.utils import generate_open_token
        token = generate_open_token(self.clead.id, self.step.id)
        res = self.client.get(
            f'/o/?t={token}',
            HTTP_HOST='track.other.test',
        )
        self.assertEqual(res.status_code, 200)
        self.clead.refresh_from_db()
        self.assertIsNone(self.clead.last_opened_at)


class EmailTemplateUseEndpointTests(APITestCase):
    def setUp(self):
        from campaigns.models import EmailTemplate

        self.org = Organization.objects.create(name='Template Org')
        self.other_org = Organization.objects.create(name='Other Template Org')
        self.user = User.objects.create_user(
            email='templates@orga.test', password='testpass123',
            organization=self.org, role='MEMBER', is_email_verified=True,
        )
        self.template = EmailTemplate.objects.create(
            organization=self.org, name='Intro', subject='Hi', body='Body', usage_count=3,
        )
        self.other_template = EmailTemplate.objects.create(
            organization=self.other_org, name='Theirs', subject='Hi', body='Body', usage_count=7,
        )
        self.client.force_authenticate(user=self.user)

    def test_use_increments_usage_count_and_returns_template(self):
        res = self.client.post(f'/api/v1/email-templates/{self.template.id}/use/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['usage_count'], 4)
        self.template.refresh_from_db()
        self.assertEqual(self.template.usage_count, 4)

    def test_use_increments_from_db_value_not_stale_client_count(self):
        type(self.template).objects.filter(pk=self.template.pk).update(usage_count=10)
        res = self.client.post(f'/api/v1/email-templates/{self.template.id}/use/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['usage_count'], 11)

    def test_use_is_scoped_to_own_organization(self):
        res = self.client.post(f'/api/v1/email-templates/{self.other_template.id}/use/')
        self.assertEqual(res.status_code, 404)
        self.other_template.refresh_from_db()
        self.assertEqual(self.other_template.usage_count, 7)

    def test_use_requires_authentication(self):
        self.client.force_authenticate(user=None)
        res = self.client.post(f'/api/v1/email-templates/{self.template.id}/use/')
        self.assertIn(res.status_code, (401, 403))
        self.template.refresh_from_db()
        self.assertEqual(self.template.usage_count, 3)


class EmailTemplateRBACTests(APITestCase):
    def setUp(self):
        from campaigns.models import EmailTemplate

        self.org = Organization.objects.create(name='Template RBAC Org')
        self.member = User.objects.create_user(
            email='member@tplrbac.test', password='testpass123',
            organization=self.org, role='MEMBER', is_email_verified=True,
        )
        self.manager = User.objects.create_user(
            email='manager@tplrbac.test', password='testpass123',
            organization=self.org, role='MANAGER', is_email_verified=True,
        )
        self.admin = User.objects.create_user(
            email='admin@tplrbac.test', password='testpass123',
            organization=self.org, role='ADMIN', is_email_verified=True,
        )
        self.template = EmailTemplate.objects.create(
            organization=self.org, name='Shared Intro', subject='Hi', body='Body', usage_count=1,
        )
        self.EmailTemplate = EmailTemplate

    def test_member_can_read_and_use_but_cannot_write(self):
        self.client.force_authenticate(user=self.member)
        self.assertEqual(self.client.get('/api/v1/email-templates/').status_code, 200)
        self.assertEqual(
            self.client.get(f'/api/v1/email-templates/{self.template.id}/').status_code, 200
        )
        self.assertEqual(
            self.client.post(f'/api/v1/email-templates/{self.template.id}/use/').status_code, 200
        )

        create_res = self.client.post(
            '/api/v1/email-templates/',
            {'name': 'Sneaky', 'subject': 'S', 'body': 'B'},
            format='json',
        )
        self.assertEqual(create_res.status_code, 403)
        put_res = self.client.put(
            f'/api/v1/email-templates/{self.template.id}/',
            {'name': 'Edited', 'subject': 'S', 'body': 'B'},
            format='json',
        )
        self.assertEqual(put_res.status_code, 403)
        patch_res = self.client.patch(
            f'/api/v1/email-templates/{self.template.id}/',
            {'name': 'Patched'},
            format='json',
        )
        self.assertEqual(patch_res.status_code, 403)
        delete_res = self.client.delete(f'/api/v1/email-templates/{self.template.id}/')
        self.assertEqual(delete_res.status_code, 403)
        self.assertTrue(self.EmailTemplate.objects.filter(pk=self.template.pk).exists())

    def test_manager_and_admin_can_manage_templates(self):
        for role_name, user in (('manager', self.manager), ('admin', self.admin)):
            with self.subTest(role=role_name):
                self.client.force_authenticate(user=user)
                create_res = self.client.post(
                    '/api/v1/email-templates/',
                    {'name': f'{role_name} tpl', 'subject': 'S', 'body': 'B'},
                    format='json',
                )
                self.assertEqual(create_res.status_code, 201)
                tpl_id = create_res.data['id']
                put_res = self.client.put(
                    f'/api/v1/email-templates/{tpl_id}/',
                    {'name': f'{role_name} put', 'subject': 'S2', 'body': 'B2'},
                    format='json',
                )
                self.assertEqual(put_res.status_code, 200)
                patch_res = self.client.patch(
                    f'/api/v1/email-templates/{tpl_id}/',
                    {'name': f'{role_name} patched'},
                    format='json',
                )
                self.assertEqual(patch_res.status_code, 200)
                delete_res = self.client.delete(f'/api/v1/email-templates/{tpl_id}/')
                self.assertEqual(delete_res.status_code, 204)


class SequenceStepCreateTests(APITestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name='Sequence Org')
        self.other_organization = Organization.objects.create(name='Other Sequence Org')
        self.user = User.objects.create_user(
            email='manager@sequence.test', password='StrongPass123!',
            organization=self.organization, role='MANAGER', is_email_verified=True,
        )
        self.campaign = Campaign.objects.create(organization=self.organization, name='Sequence campaign')
        self.other_campaign = Campaign.objects.create(
            organization=self.other_organization, name='Foreign campaign',
        )

    def _create_step(self, campaign_pk=None, payload=None):
        kwargs = {} if campaign_pk is None else {'campaign_pk': campaign_pk}
        request = APIRequestFactory().post(
            '/api/v1/campaigns/steps/',
            payload or {'step_order': 1, 'channel_type': 'EMAIL'},
            format='json',
        )
        force_authenticate(request, user=self.user)
        view = SequenceStepViewSet.as_view({'post': 'create'})
        return view(request, **kwargs)

    def test_create_returns_400_for_missing_or_malformed_campaign_pk(self):
        for campaign_pk in (None, '', 'not-a-uuid'):
            with self.subTest(campaign_pk=campaign_pk):
                response = self._create_step(campaign_pk=campaign_pk)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('campaign_pk', response.data)
        self.assertFalse(SequenceStep.objects.exists())

    def test_create_returns_404_for_unknown_or_foreign_campaign(self):
        for campaign_pk in (str(uuid.uuid4()), str(self.other_campaign.id)):
            with self.subTest(campaign_pk=campaign_pk):
                response = self._create_step(campaign_pk=campaign_pk)
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(SequenceStep.objects.exists())

    def test_create_attaches_step_to_campaign_and_caller_organization(self):
        response = self._create_step(
            campaign_pk=str(self.campaign.id),
            payload={'step_order': 1, 'channel_type': 'EMAIL', 'template_subject': 'Hello'},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        step = SequenceStep.objects.get()
        self.assertEqual(step.campaign_id, self.campaign.id)
        self.assertEqual(step.organization_id, self.organization.id)
        self.assertEqual(response.data['step_order'], 1)


class ConnectedAccountRoleTests(APITestCase):
    endpoint = '/api/v1/connected-accounts/'

    def setUp(self):
        self.org = Organization.objects.create(name='Permission Org')
        self.other_org = Organization.objects.create(name='Other Permission Org')
        self.member = self.make_user('member', User.ROLE_MEMBER)
        self.manager = self.make_user('manager', User.ROLE_MANAGER)
        self.admin = self.make_user('admin', User.ROLE_ADMIN)
        self.legacy = self.make_user('legacy', User.ROLE_LEGACY_USER)
        self.own = self.make_account(self.member, 'personal')
        self.other = self.make_account(self.manager, 'manager')
        self.shared = self.make_account(None, 'shared')
        self.foreign = self.make_account(None, 'foreign', self.other_org)

    def make_user(self, name, role):
        return User.objects.create_user(
            email=f'{name}@example.test', password='SyntheticPassword123!',
            organization=self.org, role=role, is_email_verified=True,
        )

    def make_account(self, owner, name, org=None):
        return ConnectedEmailAccount._default_manager.create(
            organization=org or self.org, connected_by=owner,
            email_address=f'{name}@example.test', provider='CUSTOM',
            access_token='synthetic-access', refresh_token='synthetic-refresh',
        )

    def test_role_scoped_listing(self):
        for user, expected in (
            (self.member, {self.own.pk}),
            (self.legacy, set()),
            (self.manager, {self.own.pk, self.other.pk, self.shared.pk}),
            (self.admin, {self.own.pk, self.other.pk, self.shared.pk}),
        ):
            with self.subTest(role=user.role):
                self.client.force_authenticate(user)
                response = self.client.get(self.endpoint)
                self.assertEqual(response.status_code, 200)
                self.assertEqual({row['id'] for row in response.data}, {str(pk) for pk in expected})
                for row in response.data:
                    self.assertFalse({'smtp_password', 'imap_password', 'access_token', 'refresh_token'} & row.keys())

    def test_cross_tenant_delete_is_not_found_for_every_role(self):
        for user in (self.member, self.legacy, self.manager, self.admin):
            with self.subTest(role=user.role):
                self.client.force_authenticate(user)
                self.assertEqual(self.client.delete(f'{self.endpoint}{self.foreign.pk}/').status_code, 404)
                self.assertTrue(ConnectedEmailAccount._default_manager.filter(pk=self.foreign.pk).exists())

    def test_member_cannot_disconnect_other_or_shared_mailbox(self):
        self.client.force_authenticate(self.member)
        matching = self.make_account(None, 'member')
        for account in (self.other, self.shared, matching):
            with self.subTest(account=account.pk):
                self.assertEqual(self.client.delete(f'{self.endpoint}{account.pk}/').status_code, 403)
                self.assertTrue(ConnectedEmailAccount._default_manager.filter(pk=account.pk).exists())
        self.assertEqual(self.client.delete(f'{self.endpoint}{self.own.pk}/').status_code, 204)

    def test_manager_and_admin_can_disconnect_org_accounts(self):
        for user in (self.manager, self.admin):
            with self.subTest(role=user.role):
                account = self.make_account(None, user.role.lower())
                self.client.force_authenticate(user)
                self.assertEqual(self.client.delete(f'{self.endpoint}{account.pk}/').status_code, 204)
                self.assertFalse(ConnectedEmailAccount._default_manager.filter(pk=account.pk).exists())

    def test_post_is_scoped_to_authenticated_owner(self):
        self.client.force_authenticate(self.manager)
        payload = {
            'email_address': self.own.email_address,
            'organization': str(self.other_org.pk),
            'connected_by': str(self.member.pk),
            'smtp_host': 'smtp.example.test', 'smtp_port': 587,
            'smtp_password': 'synthetic-smtp-password',
            'imap_host': 'imap.example.test', 'imap_port': 993,
            'imap_password': 'synthetic-imap-password',
        }
        response = self.client.post(self.endpoint, payload, format='json')
        self.assertEqual(response.status_code, 201)
        account = ConnectedEmailAccount._default_manager.get(pk=response.data['id'])
        self.assertEqual(account.connected_by_id, self.manager.pk)
        self.assertEqual(account.organization_id, self.org.pk)
        self.own.refresh_from_db()
        self.assertEqual(self.own.access_token, 'synthetic-access')
        self.assertNotIn('synthetic-smtp-password', str(response.data))
        self.assertNotIn('synthetic-imap-password', str(response.data))

    def test_missing_credentials_do_not_echo_other_password(self):
        self.client.force_authenticate(self.manager)
        payload = {
            'email_address': 'new@example.test',
            'smtp_host': 'smtp.example.test', 'smtp_port': 587,
            'smtp_password': 'synthetic-smtp-password',
            'imap_host': 'imap.example.test', 'imap_port': 993,
            'imap_password': 'synthetic-imap-password',
        }
        for missing in ('smtp_password', 'imap_password'):
            with self.subTest(missing=missing):
                response = self.client.post(self.endpoint, {**payload, missing: ''}, format='json')
                self.assertEqual(response.status_code, 400)
                self.assertIn(missing, response.data)
                self.assertNotIn('synthetic-smtp-password', str(response.data))
                self.assertNotIn('synthetic-imap-password', str(response.data))
        self.assertFalse(ConnectedEmailAccount._default_manager.filter(
            organization=self.org, email_address=payload['email_address'],
        ).exists())

    def test_connection_failures_do_not_echo_or_log_credentials(self):
        self.client.force_authenticate(self.manager)
        secret = 'synthetic-private-credential-banner'
        payload = {
            'smtp_host': 'smtp.example.test', 'smtp_password': secret,
            'imap_host': 'imap.example.test', 'imap_password': secret,
        }
        for protocol in ('smtp', 'imap'):
            with self.subTest(protocol=protocol):
                with patch('campaigns.views._validate_public_mail_host'), patch(
                    'campaigns.mailbox_service._connect_smtp',
                    side_effect=RuntimeError(secret) if protocol == 'smtp' else None,
                ), patch(
                    'campaigns.mailbox_service._connect_imap',
                    side_effect=RuntimeError(secret) if protocol == 'imap' else None,
                ), self.assertLogs('campaigns.views', level='WARNING') as logs:
                    response = self.client.post(
                        self.endpoint + 'test-connection/', payload, format='json',
                    )
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.data['ok'])
                self.assertNotIn(secret, str(response.data))
                self.assertNotIn(secret, '\n'.join(logs.output))


class SequenceIdentityTests(APITestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='Sequence identity')
        self.user = User.objects.create_user(
            email='sequence-owner@example.test', password='StrongPass123!',
            organization=self.org, role='ADMIN',
        )
        self.client.force_authenticate(self.user)
        self.campaign = Campaign.objects.create(
            organization=self.org, name='Sequence', status='ACTIVE',
        )
        self.steps = [SequenceStep.objects.create(
            organization=self.org, campaign=self.campaign, step_order=i,
            channel_type='EMAIL', template_subject=f'Step {i}',
        ) for i in (1, 2)]
        lead = Lead.objects.create(organization=self.org, email='sequence@example.test')
        self.enrollment = CampaignLead.objects.create(
            organization=self.org, campaign=self.campaign, lead=lead,
            current_step=self.steps[1], status='ACTIVE',
            next_execution_time=timezone.now(),
        )
        self.url = f'/api/v1/campaigns/{self.campaign.pk}/'

    def payload(self, step):
        return {'id': str(step.pk), 'type': 'EMAIL', 'subject': 'Edited'}

    def test_edit_append_and_reorder_preserve_current_step(self):
        first, second = map(self.payload, self.steps)
        scheduled = self.enrollment.next_execution_time
        for steps in ([first, second], [first, second, {'id': None, 'type': 'WAIT'}]):
            response = self.client.patch(self.url, {'steps': steps}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.enrollment.refresh_from_db()
            self.assertEqual(self.enrollment.current_step_id, self.steps[1].pk)
            self.assertEqual(self.enrollment.next_execution_time, scheduled)
        third = response.data['steps'][2]
        response = self.client.patch(self.url, {'steps': [second, first, third]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.current_step_id, self.steps[1].pk)
        self.assertEqual(self.enrollment.current_step.step_order, 1)
        self.assertEqual(self.enrollment.next_execution_time, scheduled)

    def test_removed_current_step_does_not_restart(self):
        response = self.client.patch(self.url, {'steps': [self.payload(self.steps[0])]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.enrollment.refresh_from_db()
        self.assertIsNone(self.enrollment.current_step_id)
        self.assertEqual(self.enrollment.status, 'SKIPPED')
        self.assertIsNone(self.enrollment.next_execution_time)

    def test_legacy_payload_preserves_order_identity(self):
        response = self.client.patch(self.url, {'steps': [{'type': 'EMAIL'}, {'type': 'EMAIL'}]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.current_step_id, self.steps[1].pk)

    def test_invalid_ids_roll_back_campaign_update(self):
        other = Campaign.objects.create(organization=self.org, name='Other')
        foreign = SequenceStep.objects.create(
            organization=self.org, campaign=other, step_order=1, channel_type='EMAIL',
        )
        for steps in ([self.payload(foreign)], [self.payload(self.steps[0])] * 2):
            response = self.client.patch(self.url, {'name': 'Changed', 'steps': steps}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.campaign.refresh_from_db()
            self.assertEqual(self.campaign.name, 'Sequence')
            self.assertEqual(self.campaign.steps.count(), 2)


@override_settings(AUTH_RATE_LIMIT_PER_MINUTE=0)
class OAuthAndConnectedAccountEmailVerificationTests(APITestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='Verified Org')
        self.other_org = Organization.objects.create(name='Other Verified Org')
        self.unverified_user = User.objects.create_user(
            email='unverified@acme.test',
            password='StrongPass123!',
            organization=self.org,
            role=User.ROLE_MANAGER,
            is_email_verified=False,
        )
        self.verified_user = User.objects.create_user(
            email='verified@acme.test',
            password='StrongPass123!',
            organization=self.org,
            role=User.ROLE_MANAGER,
            is_email_verified=True,
        )
        self.account = ConnectedEmailAccount._default_manager.create(
            organization=self.org,
            connected_by=self.unverified_user,
            email_address='mailbox@acme.test',
            provider='CUSTOM',
            access_token='synthetic-access',
        )

    def _signed_state(self, user, org):
        return signing.dumps(
            {
                'user_id': str(user.id),
                'org_id': str(org.id),
                'frontend_origin': 'https://app.example.test',
            },
            salt='leadorbit-google-oauth-state',
        )

    @override_settings(GOOGLE_CLIENT_ID='test-client', GOOGLE_CLIENT_SECRET='test-secret')
    @patch('campaigns.google_auth_views._google_consent_url', return_value='unused')
    def test_google_start_rejects_non_object_payloads(self, consent):
        self.client.force_authenticate(self.verified_user)
        for body in NON_OBJECT_JSON:
            with self.subTest(body=body):
                response = self.client.post('/api/v1/auth/google/start/', body, content_type='application/json')
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {'detail': 'Request body must be a JSON object.'})
        consent.assert_not_called()

    @override_settings(GOOGLE_CLIENT_ID='test-client', GOOGLE_CLIENT_SECRET='test-secret')
    def test_google_start_accepts_supported_payload_formats(self):
        self.client.force_authenticate(self.verified_user)
        for options in supported_bodies({'frontend_origin': 'https://app.example.test'}):
            with self.subTest(encoding=options.get('format', 'form')):
                response = self.client.post('/api/v1/auth/google/start/', **options)
                self.assertEqual(response.status_code, 200)
                params = parse_qs(urlparse(response.data['url']).query)
                state = signing.loads(params['state'][0], salt='leadorbit-google-oauth-state', max_age=600)
                self.assertEqual(state['user_id'], str(self.verified_user.pk))
                self.assertEqual(state['org_id'], str(self.org.pk))

    @patch('campaigns.google_auth_views.requests.get')
    @patch('campaigns.google_auth_views.requests.post')
    def test_callback_token_exchange_failure_sanitizes_logs(self, post, get):
        post.return_value.status_code = 400
        post.return_value.text = 'private-exchange-body'
        state = self._signed_state(self.verified_user, self.org)
        with self.assertLogs('campaigns.google_auth_views', level='ERROR') as logs:
            response = self.client.get('/api/v1/auth/google/callback', {'code': 'private-code', 'state': state})
        post.assert_called_once()
        get.assert_not_called()
        self.assertEqual(response.status_code, 302)
        self.assertIn('google_auth=error', response['Location'])
        self.assertIn('reason=token_exchange_failed', response['Location'])
        self.assertFalse(ConnectedEmailAccount._default_manager.filter(provider='GOOGLE').exists())
        assert_safe_oauth_log(
            self, logs, 'Token exchange', 400, post.return_value.text, 'private-code', self.verified_user.email,
        )

    def _exchange(self, email, tokens):
        now = datetime(2026, 12, 25, 9, 0, tzinfo=dt_timezone.utc)
        state = self._signed_state(self.verified_user, self.org)
        with patch('campaigns.google_auth_views.requests.post') as post, \
                patch('campaigns.google_auth_views.requests.get') as get, \
                patch('campaigns.google_auth_views.timezone.now', return_value=now):
            post.return_value.status_code = get.return_value.status_code = 200
            post.return_value.json.return_value = {'access_token': 'new-access', **tokens}
            get.return_value.json.return_value = {'email': email}
            response = self.client.get('/api/v1/auth/google/callback', {'code': 'test-code', 'state': state})
        post.assert_called_once()
        get.assert_called_once()
        self.assertEqual(response.status_code, 302)
        return now, response['Location']

    def test_callback_normalizes_expiry_values(self):
        cases = (
            (90, 90), ('7200', 7200), (' 120 ', 120), (None, 3600), (0, 3600), (-1, 3600),
            (True, 3600), (False, 3600), (1.5, 3600), (60.0, 3600), ('bad', 3600),
            ('1.5', 3600), ('0', 3600), ([], 3600), ({}, 3600), (10**12, 3600), (10**30, 3600),
        )
        payloads = [({}, 3600)] + [({'expires_in': value}, seconds) for value, seconds in cases]
        for index, (tokens, seconds) in enumerate(payloads):
            with self.subTest(tokens=tokens):
                email = f'sender{index}@example.test'
                now, location = self._exchange(email, tokens)
                self.assertIn('google_auth=connected', location)
                account = ConnectedEmailAccount._default_manager.get(
                    organization=self.org, connected_by=self.verified_user, email_address=email, provider='GOOGLE',
                )
                self.assertEqual(account.token_expiry, now + timedelta(seconds=seconds))

    def test_callback_expiry_update_preserves_account_ownership(self):
        email = 'renew@example.test'
        accounts = ConnectedEmailAccount._default_manager
        other = accounts.create(organization=self.other_org, email_address=email, provider='GOOGLE',
                                access_token='other-access')
        account = accounts.create(organization=self.org, connected_by=self.verified_user, provider='GOOGLE',
                                  email_address=email, refresh_token='keep-refresh')
        now, location = self._exchange(email, {'expires_in': 1800})
        self.assertIn('google_auth=updated', location)
        account.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(account.access_token, 'new-access')
        self.assertEqual(account.refresh_token, 'keep-refresh')
        self.assertEqual(account.token_expiry, now + timedelta(seconds=1800))
        self.assertEqual(account.connected_by, self.verified_user)
        self.assertEqual(account.organization, self.org)
        self.assertEqual(other.access_token, 'other-access')
        self.assertIsNone(other.connected_by)
        self.assertIsNone(other.token_expiry)
        self.assertEqual(accounts.filter(provider='GOOGLE', email_address=email).count(), 2)

    def test_callback_does_not_claim_foreign_legacy_account(self):
        email = 'legacy@example.test'
        accounts = ConnectedEmailAccount._default_manager
        foreign = accounts.create(
            organization=self.other_org, connected_by=None, provider='GOOGLE', email_address=email,
            access_token='foreign-access', refresh_token='foreign-refresh',
            token_expiry=datetime(2026, 1, 1, tzinfo=dt_timezone.utc),
        )
        matching = accounts.filter(provider='GOOGLE', email_address__iexact=email)
        # With no local owner match, the callback must check the legacy mailbox path.
        self.assertEqual(matching.get().pk, foreign.pk)
        before = accounts.values().get(pk=foreign.pk)

        now, location = self._exchange(email, {'expires_in': 900, 'refresh_token': 'local-refresh'})
        params = parse_qs(urlparse(location).query)
        self.assertEqual(params['google_auth'], ['connected'])
        self.assertEqual(params['email'], [email])
        self.assertEqual(matching.count(), 2)
        local = matching.get(organization=self.org, connected_by=self.verified_user)
        self.assertNotEqual(local.pk, foreign.pk)
        self.assertEqual(local.access_token, 'new-access')
        self.assertEqual(local.refresh_token, 'local-refresh')
        self.assertEqual(local.token_expiry, now + timedelta(seconds=900))
        self.assertEqual(accounts.values().get(pk=foreign.pk), before)

    def test_unverified_user_receives_403_across_oauth_and_connected_account_views(self):
        self.client.force_authenticate(self.unverified_user)

        start_res = self.client.post('/api/v1/auth/google/start/', {}, format='json')
        self.assertEqual(start_res.status_code, 403)

        list_res = self.client.get('/api/v1/connected-accounts/')
        self.assertEqual(list_res.status_code, 403)

        create_res = self.client.post(
            '/api/v1/connected-accounts/',
            {'email_address': 'new@acme.test'},
            format='json',
        )
        self.assertEqual(create_res.status_code, 403)

        delete_res = self.client.delete(f'/api/v1/connected-accounts/{self.account.pk}/')
        self.assertEqual(delete_res.status_code, 403)
        self.assertTrue(
            ConnectedEmailAccount._default_manager.filter(pk=self.account.pk).exists()
        )

    def test_callback_rejects_inactive_unverified_and_mismatched_org_users(self):
        inactive_user = User.objects.create_user(
            email='inactive@acme.test',
            password='StrongPass123!',
            organization=self.org,
            role=User.ROLE_MEMBER,
            is_active=False,
            is_email_verified=True,
        )
        cases = (
            (inactive_user, self.org, 'inactive user'),
            (self.unverified_user, self.org, 'unverified user'),
            (self.verified_user, self.other_org, 'mismatched org'),
        )
        for user, org, label in cases:
            with self.subTest(case=label), patch('campaigns.google_auth_views.requests.post') as mock_post:
                response = self.client.get(
                    '/api/v1/auth/google/callback',
                    {'code': 'auth-code', 'state': self._signed_state(user, org)},
                )
                self.assertEqual(response.status_code, 302)
                self.assertIn('google_auth=error', response['Location'])
                self.assertIn('reason=no_user', response['Location'])
                mock_post.assert_not_called()

    def test_callback_handles_non_200_and_invalid_json_userinfo_response(self):
        state = self._signed_state(self.verified_user, self.org)

        for status_code, json_side_effect, label in (
            (502, {'email': 'sender@acme.test'}, 'non-200 status'),
            (200, ValueError('invalid json'), 'invalid json'),
        ):
            with self.subTest(case=label), patch(
                'campaigns.google_auth_views.requests.post'
            ) as mock_post, patch(
                'campaigns.google_auth_views.requests.get'
            ) as mock_get:
                mock_post.return_value.status_code = 200
                mock_post.return_value.json.return_value = {
                    'access_token': 'access-token',
                    'refresh_token': 'refresh-token',
                    'expires_in': 3600,
                }
                mock_get.return_value.status_code = status_code
                if isinstance(json_side_effect, Exception):
                    mock_get.return_value.json.side_effect = json_side_effect
                else:
                    mock_get.return_value.json.return_value = json_side_effect

                response = self.client.get(
                    '/api/v1/auth/google/callback',
                    {'code': 'auth-code', 'state': state},
                )
                self.assertEqual(response.status_code, 302)
                self.assertIn('google_auth=error', response['Location'])
                self.assertIn('reason=userinfo_failed', response['Location'])
                self.assertFalse(
                    ConnectedEmailAccount._default_manager.filter(
                        organization=self.org,
                        provider='GOOGLE',
                    ).exists()
                )

    def test_callback_handles_invalid_token_json_and_non_string_userinfo_email(self):
        state = self._signed_state(self.verified_user, self.org)

        for token_payload, label in (
            (ValueError('invalid json'), 'invalid token json'),
            (['unexpected-list'], 'non-dict token json'),
        ):
            with self.subTest(case=label), patch('campaigns.google_auth_views.requests.post') as mock_post:
                mock_post.return_value.status_code = 200
                if isinstance(token_payload, Exception):
                    mock_post.return_value.json.side_effect = token_payload
                else:
                    mock_post.return_value.json.return_value = token_payload

                response = self.client.get(
                    '/api/v1/auth/google/callback',
                    {'code': 'auth-code', 'state': state},
                )
                self.assertEqual(response.status_code, 302)
                self.assertIn('google_auth=error', response['Location'])
                self.assertIn('reason=token_exchange_failed', response['Location'])

        with patch('campaigns.google_auth_views.requests.post') as mock_post, patch(
            'campaigns.google_auth_views.requests.get'
        ) as mock_get:
            mock_post.return_value.status_code = 200
            mock_post.return_value.json.return_value = {'access_token': 'access-token'}
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {'email': ['sender@acme.test']}

            response = self.client.get(
                '/api/v1/auth/google/callback',
                {'code': 'auth-code', 'state': state},
            )
            self.assertEqual(response.status_code, 302)
            self.assertIn('google_auth=error', response['Location'])
            self.assertIn('reason=no_email', response['Location'])


class MailboxCredentialAndTransportSecurityTests(APITestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='Security Test Org')
        self.user = User.objects.create_user(
            email='sec-owner@example.test',
            password='StrongPassword123!',
            organization=self.org,
            role=User.ROLE_MANAGER,
            is_email_verified=True,
        )
        self.client.force_authenticate(self.user)

    def test_invalid_token_logs_warning_and_never_double_encrypts(self):
        from cryptography.fernet import Fernet
        from campaigns.fields import decrypt_mailbox_credential, encrypt_mailbox_credential

        other_fernet = Fernet(Fernet.generate_key())
        foreign_token = other_fernet.encrypt(b'super-secret-mailbox-pass').decode('utf-8')
        foreign_ciphertext = f'enc::{foreign_token}'
        with self.assertLogs('campaigns.fields', level='WARNING') as logs:
            decrypted = decrypt_mailbox_credential(foreign_ciphertext)
            encrypted_again = encrypt_mailbox_credential(decrypted)

        self.assertEqual(decrypted, foreign_ciphertext)
        self.assertEqual(encrypted_again, foreign_ciphertext)
        log_text = '\n'.join(logs.output)
        self.assertIn('Failed to decrypt mailbox credential', log_text)
        self.assertIn('Refusing to re-encrypt already-encrypted mailbox credential', log_text)
        self.assertNotIn('super-secret-mailbox-pass', log_text)
        self.assertNotIn(foreign_token, log_text)

    def test_connected_accounts_post_rejects_private_smtp_and_imap_hosts(self):
        base_payload = {
            'email_address': 'mailbox@example.test',
            'smtp_host': 'smtp.example.test',
            'smtp_port': 587,
            'smtp_password': 'smtp-password',
            'imap_host': 'imap.example.test',
            'imap_port': 993,
            'imap_password': 'imap-password',
        }
        for unsafe in ('127.0.0.1', '169.254.169.254', '10.0.0.5', 'localhost', 'mail.internal'):
            with self.subTest(field='smtp_host', host=unsafe):
                res = self.client.post(
                    '/api/v1/connected-accounts/',
                    {**base_payload, 'smtp_host': unsafe},
                    format='json',
                )
                self.assertEqual(res.status_code, 400)
                self.assertIn('smtp_host', res.data)

            with self.subTest(field='imap_host', host=unsafe):
                res = self.client.post(
                    '/api/v1/connected-accounts/',
                    {**base_payload, 'imap_host': unsafe},
                    format='json',
                )
                self.assertEqual(res.status_code, 400)
                self.assertIn('imap_host', res.data)

    def test_test_connection_parses_booleans_strictly_and_rejects_tls_ssl_conflict(self):
        with patch('campaigns.views._validate_public_mail_host', return_value=None):
            res_both = self.client.post(
                '/api/v1/connected-accounts/test-connection/',
                {
                    'smtp_host': 'smtp.example.com',
                    'smtp_use_tls': True,
                    'smtp_use_ssl': True,
                },
                format='json',
            )
            self.assertEqual(res_both.status_code, 400)
            self.assertIn('not both', res_both.data['detail'])

            # String "false" for both must be treated as False, not truthy
            res_neither = self.client.post(
                '/api/v1/connected-accounts/test-connection/',
                {
                    'smtp_host': 'smtp.example.com',
                    'smtp_use_tls': 'false',
                    'smtp_use_ssl': 'false',
                },
                format='json',
            )
            self.assertEqual(res_neither.status_code, 400)
            self.assertIn('TLS or SSL', res_neither.data['detail'])

    def test_gmail_get_credentials_makes_naive_expiry_timezone_aware(self):
        from unittest.mock import MagicMock
        from campaigns.gmail_service import _get_credentials

        from datetime import timezone as dt_timezone
        aware_past = datetime(2020, 1, 1, 0, 0, 0, tzinfo=dt_timezone.utc)
        account = ConnectedEmailAccount.objects.create(
            organization=self.org,
            connected_by=self.user,
            provider='GMAIL',
            email_address='gmail@example.test',
            access_token='old-tok',
            refresh_token='ref-tok',
            token_expiry=aware_past,
        )
        fake_creds = MagicMock()
        fake_creds.expired = True
        fake_creds.refresh_token = 'ref-tok'
        fake_creds.token = 'new-tok'
        fake_creds.expiry = datetime(2026, 12, 25, 12, 0, 0)  # naive UTC datetime

        with patch('campaigns.gmail_service.Credentials', return_value=fake_creds) as creds_cls:
            _get_credentials(account)

        passed_expiry = creds_cls.call_args.kwargs['expiry']
        self.assertEqual(passed_expiry, datetime(2020, 1, 1, 0, 0, 0))
        self.assertIsNone(passed_expiry.tzinfo)

        self.assertIsNotNone(account.token_expiry)
        self.assertFalse(timezone.is_naive(account.token_expiry))

        account.refresh_from_db()
        self.assertIsNotNone(account.token_expiry)
        self.assertFalse(timezone.is_naive(account.token_expiry))

    def test_send_gmail_and_send_smtp_strip_header_control_chars(self):
        import base64
        from email import policy
        from email.parser import BytesParser
        from unittest.mock import MagicMock

        account = ConnectedEmailAccount.objects.create(
            organization=self.org,
            connected_by=self.user,
            provider='CUSTOM',
            email_address='sender@example.test',
            smtp_host='smtp.example.test',
            smtp_port=587,
        )

        # Gmail API path
        fake_service = MagicMock()
        fake_service.users.return_value.messages.return_value.send.return_value.execute.return_value = {'id': 'g-1'}
        with patch('campaigns.gmail_service._build_service', return_value=fake_service):
            from campaigns.gmail_service import send_gmail
            send_gmail(
                account,
                'victim@example.test\r\nBcc: evil@attacker.test',
                'Hello\r\nX-Injected: bad',
                '<p>Hi</p>',
            )
        sent_raw = fake_service.users.return_value.messages.return_value.send.call_args.kwargs['body']['raw']
        parsed_gmail = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(sent_raw))
        self.assertNotIn('\r', parsed_gmail['to'])
        self.assertNotIn('\n', parsed_gmail['to'])
        self.assertNotIn('\r', parsed_gmail['subject'])
        self.assertNotIn('\n', parsed_gmail['subject'])

        # SMTP path
        fake_smtp = MagicMock()
        with patch('campaigns.mailbox_service._connect_smtp', return_value=fake_smtp):
            from campaigns.mailbox_service import send_smtp_email
            send_smtp_email(
                account,
                'victim@example.test\nBcc: evil@attacker.test',
                'Subject\r\nInjected: 1',
                '<p>Hi</p>',
            )
        raw_smtp = fake_smtp.sendmail.call_args.args[2]
        parsed_smtp = BytesParser(policy=policy.default).parsebytes(raw_smtp.encode('utf-8'))
        self.assertNotIn('\r', parsed_smtp['To'])
        self.assertNotIn('\n', parsed_smtp['To'])
        self.assertNotIn('\r', parsed_smtp['Subject'])
        self.assertNotIn('\n', parsed_smtp['Subject'])

    def test_crafted_fernet_shaped_fresh_password_is_encrypted_at_rest(self):
        import base64
        from cryptography.fernet import Fernet
        from django.db import connection
        from campaigns.fields import decrypt_mailbox_credential, encrypt_mailbox_credential

        fake_token = base64.urlsafe_b64encode(b'\x80' + b'A' * 72).decode('ascii')
        crafted_plaintext = f'enc::{fake_token}'
        encrypted = encrypt_mailbox_credential(crafted_plaintext)
        self.assertNotEqual(encrypted, crafted_plaintext)
        self.assertEqual(decrypt_mailbox_credential(encrypted), crafted_plaintext)

        # Stored foreign ciphertext loaded via ORM must remain un-re-encrypted on unrelated save
        other_token = Fernet(Fernet.generate_key()).encrypt(b'kept-secret').decode('utf-8')
        foreign_ciphertext = f'enc::{other_token}'
        account = ConnectedEmailAccount.objects.create(
            organization=self.org,
            connected_by=self.user,
            provider='CUSTOM',
            email_address='preserve@example.test',
            smtp_password=crafted_plaintext,
        )
        db_pk = ConnectedEmailAccount._meta.pk.get_db_prep_value(account.id, connection)
        with connection.cursor() as cursor:
            cursor.execute(
                'UPDATE campaigns_connectedemailaccount SET smtp_password = %s WHERE id = %s',
                [foreign_ciphertext, db_pk],
            )

        reloaded = ConnectedEmailAccount.objects.get(id=account.id)
        reloaded.display_name = 'Updated Display Name'
        reloaded.save()

        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT smtp_password FROM campaigns_connectedemailaccount WHERE id = %s',
                [db_pk],
            )
            raw_stored = cursor.fetchone()[0]
        self.assertEqual(raw_stored, foreign_ciphertext)

    def test_connect_smtp_and_imap_reject_private_or_unresolved_hosts(self):
        from types import SimpleNamespace
        from campaigns.mailbox_service import _connect_imap, _connect_smtp

        account = SimpleNamespace(
            smtp_host='127.0.0.1',
            smtp_port=587,
            smtp_use_tls=True,
            smtp_use_ssl=False,
            imap_host='169.254.169.254',
            imap_port=993,
            imap_use_ssl=True,
            email_address='ssrf@example.test',
            smtp_username='',
            smtp_password='',
            imap_username='',
            imap_password='',
        )
        with patch('campaigns.mailbox_service._PinnedSMTP') as smtp_mock, \
             patch('campaigns.mailbox_service._PinnedIMAP4_SSL') as imap_mock:
            with self.assertRaises(ValueError):
                _connect_smtp(account)
            with self.assertRaises(ValueError):
                _connect_imap(account)
            smtp_mock.assert_not_called()
            imap_mock.assert_not_called()

        # DNS rebinding case: hostname resolves to private address at connect time
        account.smtp_host = 'rebind.example.test'
        account.imap_host = 'rebind.example.test'
        private_addr = [(2, 1, 6, '', ('10.0.0.5', 587))]
        with patch('socket.getaddrinfo', return_value=private_addr), \
             patch('campaigns.mailbox_service._PinnedSMTP') as smtp_mock, \
             patch('campaigns.mailbox_service._PinnedIMAP4_SSL') as imap_mock:
            with self.assertRaises(ValueError):
                _connect_smtp(account)
            with self.assertRaises(ValueError):
                _connect_imap(account)
            smtp_mock.assert_not_called()
            imap_mock.assert_not_called()

class MailboxTlsContextTests(SimpleTestCase):
    def _account(self, **overrides):
        values = {
            'smtp_host': 'smtp.example.test',
            'smtp_port': 465,
            'smtp_use_tls': False,
            'smtp_use_ssl': True,
            'imap_host': 'imap.example.test',
            'imap_port': 993,
            'imap_use_ssl': True,
            'email_address': 'mailbox@example.test',
            'smtp_username': 'mailbox@example.test',
            'smtp_password': 'smtp-secret',
            'imap_username': 'mailbox@example.test',
            'imap_password': 'imap-secret',
        }
        values.update(overrides)
        return SimpleNamespace(**values)
    def test_mail_host_rejects_arpa_domains(self):
        from campaigns.email_rendering import validate_public_mail_host

        with patch('socket.getaddrinfo') as dns:
            with self.assertRaises(ValueError):
                validate_public_mail_host('example.arpa', 587)

            dns.assert_not_called()
    def test_mail_host_rejects_unicode_arpa_domains(self):
        from campaigns.email_rendering import validate_public_mail_host

        with patch('socket.getaddrinfo') as dns:
            with self.assertRaises(ValueError):
                validate_public_mail_host('example\u3002arpa', 587)

            dns.assert_not_called()
    def assert_verified_context(self, context):
        import ssl

        self.assertIsInstance(context, ssl.SSLContext)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
    def test_mail_host_rejects_mapped_loopback(self):
        from campaigns.email_rendering import validate_public_mail_host

        with patch('socket.getaddrinfo') as dns:
            with self.assertRaises(ValueError):
                validate_public_mail_host('::ffff:127.0.0.1', 587)

            dns.assert_not_called()
    def test_smtp_rejects_plaintext_authentication(self):
        from campaigns.mailbox_service import _connect_smtp

        account = self._account(
            smtp_use_ssl=False,
            smtp_use_tls=False,
            smtp_port=587,
        )
        with patch('campaigns.mailbox_service.validate_public_mail_host'), \
             patch('campaigns.mailbox_service._PinnedSMTP') as smtp:
            with self.assertRaises(ValueError):
                _connect_smtp(account)

            smtp.assert_not_called()

    def test_smtp_ssl_uses_verified_context(self):
        from campaigns.mailbox_service import _connect_smtp

        with patch(
            'campaigns.mailbox_service.validate_public_mail_host',
            return_value=('smtp.example.test', '8.8.8.8'),
        ), patch('campaigns.mailbox_service._PinnedSMTP_SSL') as smtp_ssl:
            _connect_smtp(self._account())

        self.assert_verified_context(smtp_ssl.call_args.kwargs['context'])

    def test_smtp_starttls_uses_verified_context(self):
        from campaigns.mailbox_service import _connect_smtp

        account = self._account(
            smtp_port=587,
            smtp_use_ssl=False,
            smtp_use_tls=True,
        )

        with patch(
            'campaigns.mailbox_service.validate_public_mail_host',
            return_value=('smtp.example.test', '8.8.8.8'),
        ), patch('campaigns.mailbox_service._PinnedSMTP') as smtp:
            _connect_smtp(account)

        client = smtp.return_value
        self.assert_verified_context(
            client.starttls.call_args.kwargs['context']
        )

    def test_imap_ssl_uses_verified_context(self):
        from campaigns.mailbox_service import _connect_imap

        with patch(
            'campaigns.mailbox_service.validate_public_mail_host',
            return_value=('imap.example.test', '8.8.8.8'),
        ), patch('campaigns.mailbox_service._PinnedIMAP4_SSL') as imap_ssl:
            _connect_imap(self._account())

        self.assert_verified_context(
            imap_ssl.call_args.kwargs['ssl_context']
        )

    def test_non_ssl_imap_starts_tls_before_login(self):
        from campaigns.mailbox_service import _connect_imap

        account = self._account(imap_port=143, imap_use_ssl=False)

        with patch(
            'campaigns.mailbox_service.validate_public_mail_host',
            return_value=('imap.example.test', '8.8.8.8'),
        ), patch('campaigns.mailbox_service._PinnedIMAP4') as imap:
            _connect_imap(account)

        client = imap.return_value
        self.assertEqual(
            [call[0] for call in client.method_calls],
            ['starttls', 'login'],
        )
        self.assert_verified_context(
            client.starttls.call_args.kwargs['ssl_context']
        )

    def test_non_ssl_imap_does_not_login_when_starttls_fails(self):
        from campaigns.mailbox_service import _connect_imap

        account = self._account(imap_port=143, imap_use_ssl=False)

        with patch(
            'campaigns.mailbox_service.validate_public_mail_host',
            return_value=('imap.example.test', '8.8.8.8'),
        ), patch('campaigns.mailbox_service._PinnedIMAP4') as imap:
            client = imap.return_value
            client.starttls.side_effect = OSError('STARTTLS unavailable')

            with self.assertRaises(OSError):
                _connect_imap(account)

        client.login.assert_not_called()
        client.shutdown.assert_called_once_with()
    def test_smtp_socket_uses_pinned_ip_without_second_dns_lookup(self):
        import socket
        from campaigns.email_rendering import validate_public_mail_host
        from campaigns.mailbox_service import _PinnedSMTP

        public_addr = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 587))
        ]
        private_addr = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 587))
        ]

        with patch(
            'socket.getaddrinfo',
            side_effect=[public_addr, private_addr],
        ) as dns, patch('socket.socket') as socket_mock:

            hostname, pinned_ip = validate_public_mail_host(
                'smtp.example.test', 587
            )

            client = _PinnedSMTP.__new__(_PinnedSMTP)
            client._pinned_ip = pinned_ip

            client._get_socket(hostname, 587, 20)

            dns.assert_called_once()
            socket_mock.return_value.connect.assert_called_once_with(
                ('8.8.8.8', 587)
            )
    def test_imap_socket_uses_pinned_ip_without_second_dns_lookup(self):
        import socket
        from campaigns.email_rendering import validate_public_mail_host
        from campaigns.mailbox_service import _PinnedIMAP4

        public_addr = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 143))
        ]
        private_addr = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 143))
        ]

        with patch(
            'socket.getaddrinfo',
            side_effect=[public_addr, private_addr],
        ) as dns, patch('socket.socket') as socket_mock:

            hostname, pinned_ip = validate_public_mail_host(
                'imap.example.test', 143
            )

            client = _PinnedIMAP4.__new__(_PinnedIMAP4)
            client._pinned_ip = pinned_ip
            client.host = hostname
            client.port = 143

            client._create_socket(20)

            dns.assert_called_once()
            socket_mock.return_value.connect.assert_called_once_with(
                ('8.8.8.8', 143)
            )
    def test_smtp_ssl_preserves_tls_hostname(self):
        from campaigns.mailbox_service import _PinnedSMTP_SSL

        client = _PinnedSMTP_SSL.__new__(_PinnedSMTP_SSL)
        client._pinned_ip = '8.8.8.8'
        client._host = 'smtp.example.test'
        client.context = MagicMock()

        with patch(
            'campaigns.mailbox_service._create_pinned_socket'
        ) as connect:
            client._get_socket('smtp.example.test', 465, 20)

            connect.assert_called_once_with('8.8.8.8', 465, 20)

            client.context.wrap_socket.assert_called_once_with(
                connect.return_value,
                server_hostname='smtp.example.test',
            )
    def test_imap_ssl_preserves_tls_hostname(self):
        from campaigns.mailbox_service import _PinnedIMAP4_SSL

        client = _PinnedIMAP4_SSL.__new__(_PinnedIMAP4_SSL)
        client._pinned_ip = '8.8.8.8'
        client.host = 'imap.example.test'
        client.port = 993
        client.ssl_context = MagicMock()

        with patch(
            'campaigns.mailbox_service._create_pinned_socket'
        ) as connect:
            client._create_socket(20)

            connect.assert_called_once_with('8.8.8.8', 993, 20)

            client.ssl_context.wrap_socket.assert_called_once_with(
                connect.return_value,
                server_hostname='imap.example.test',
            )

class SendEmailStepClaimLockRaceTests(APITestCase):
    """Regression tests for LO-231 (#962): explicit sending claim lease vs overlapping scheduler ticks."""

    def setUp(self):
        self.organization = Organization.objects.create(name='Claim Lock Org')
        self.user = User.objects.create_user(
            email='claim-owner@acme.test',
            password='password123',
            organization=self.organization,
            role='ADMIN',
        )
        self.account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address='sender@claim.test',
            provider='GOOGLE',
            access_token='token',
            refresh_token='refresh',
        )

    def _create_enrolled_email_lead(self, email, *, delay_minutes=0, due_offset_seconds=-5):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name=f'Claim Campaign {email}',
            status='ACTIVE',
            connected_account=self.account,
        )
        step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=1,
            channel_type='EMAIL',
            delay_minutes=delay_minutes,
            template_subject='Hello {{first_name}}',
            template_body='Body for {{first_name}}',
        )
        lead = Lead.objects.create(
            organization=self.organization,
            email=email,
            first_name='Alex',
        )
        due_at = timezone.now() + timedelta(seconds=due_offset_seconds)
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=lead,
            current_step=step,
            status='ACTIVE',
            next_execution_time=due_at,
        )
        return campaign, step, clead

    def test_overlapping_scheduler_tick_during_inflight_send_does_not_double_send(self):
        campaign, step, clead = self._create_enrolled_email_lead('overlap@claim.test', delay_minutes=0)
        original_due = clead.next_execution_time
        overlap_results = []
        observed_inflight = {}

        def slow_personalize(subject, body, lead):
            fresh = CampaignLead.objects.all_tenants().get(pk=clead.pk)
            observed_inflight['sending_claimed_at'] = fresh.sending_claimed_at
            observed_inflight['sending_claim_token'] = fresh.sending_claim_token
            observed_inflight['next_execution_time'] = fresh.next_execution_time

            # Simulate an overlapping scheduler tick AND an overlapping direct send_email_step call
            # while this task is blocked in AI personalization / network I/O.
            overlap_results.append(process_active_leads_once(campaign_id=campaign.id))
            send_email_step(str(clead.id), str(step.id))
            return subject, body

        with patch('campaigns.tasks.personalize_email', side_effect=slow_personalize), \
             patch('campaigns.tasks.send_gmail', return_value='msg-once') as mock_send:
            processed = process_active_leads_once(campaign_id=campaign.id)

        self.assertEqual(processed, 1)
        self.assertEqual(overlap_results, [0])
        self.assertIsNotNone(observed_inflight['sending_claimed_at'])
        self.assertIsNotNone(observed_inflight['sending_claim_token'])
        self.assertEqual(observed_inflight['next_execution_time'], original_due)
        mock_send.assert_called_once()

        clead.refresh_from_db()
        self.assertEqual(clead.status, 'FINISHED')
        self.assertEqual(clead.last_sent_message_id, 'msg-once')
        self.assertIsNone(clead.sending_claimed_at)
        self.assertIsNone(clead.sending_claim_token)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_non_eager_celery_repeated_scheduler_ticks_do_not_enqueue_duplicates(self):
        campaign, step, clead = self._create_enrolled_email_lead('noneager@claim.test', delay_minutes=0)
        now = timezone.now()

        with patch('campaigns.tasks.send_email_step.delay') as mocked_delay:
            first_processed = process_active_leads_once(now=now, campaign_id=campaign.id)
            second_processed = process_active_leads_once(
                now=now + timedelta(seconds=60),
                campaign_id=campaign.id,
            )

        self.assertEqual(first_processed, 1)
        self.assertEqual(second_processed, 0)
        mocked_delay.assert_called_once()
        claim_token = mocked_delay.call_args.kwargs['claim_token']
        self.assertTrue(claim_token)

        clead.refresh_from_db()
        self.assertEqual(clead.sending_claim_token, claim_token)
        self.assertIsNotNone(clead.sending_claimed_at)

        # Executing the queued worker task with its matching claim_token succeeds once and clears the lease.
        with patch('campaigns.tasks.send_gmail', return_value='msg-queued') as mock_send:
            send_email_step(str(clead.id), str(step.id), claim_token=claim_token)
        mock_send.assert_called_once()

        clead.refresh_from_db()
        self.assertEqual(clead.status, 'FINISHED')
        self.assertIsNone(clead.sending_claimed_at)
        self.assertIsNone(clead.sending_claim_token)

    def test_stale_lease_recovers_after_expiry_and_rejects_zombie_claim_token(self):
        from campaigns.tasks import SEND_CLAIM_LEASE_SECONDS

        campaign, step, clead = self._create_enrolled_email_lead('stale@claim.test', delay_minutes=0)
        expired_at = timezone.now() - timedelta(seconds=SEND_CLAIM_LEASE_SECONDS + 30)
        CampaignLead.objects.all_tenants().filter(pk=clead.pk).update(
            sending_claimed_at=expired_at,
            sending_claim_token='zombie-token',
        )

        # A late task carrying an outdated/non-matching token must be rejected.
        with patch('campaigns.tasks.send_gmail', return_value='msg-wrong') as mock_wrong:
            send_email_step(str(clead.id), str(step.id), claim_token='other-stale-token')
        mock_wrong.assert_not_called()

        # Scheduler recovers the expired lease and completes the send once.
        with patch('campaigns.tasks.send_gmail', return_value='msg-recovered') as mock_send:
            processed = process_active_leads_once(campaign_id=campaign.id)
        self.assertEqual(processed, 1)
        mock_send.assert_called_once()

        # A zombie worker waking up after recovery with the old token cannot double-send.
        with patch('campaigns.tasks.send_gmail', return_value='msg-zombie') as mock_zombie:
            send_email_step(str(clead.id), str(step.id), claim_token='zombie-token')
        mock_zombie.assert_not_called()

    def test_send_email_step_guards_step_mismatch_for_email_and_non_email_steps(self):
        campaign, step1, clead = self._create_enrolled_email_lead('mismatch@claim.test')
        non_email_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='WAIT',
            delay_minutes=5,
        )
        step3 = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=3,
            channel_type='EMAIL',
            delay_minutes=0,
            template_subject='Step 3',
            template_body='Body 3',
        )
        # Advance lead to step3; stale tasks targeting step1 (EMAIL) or step2 (WAIT) must no-op.
        clead.current_step = step3
        clead.next_execution_time = timezone.now() - timedelta(seconds=5)
        clead.save(update_fields=['current_step', 'next_execution_time'])

        with patch('campaigns.tasks.send_gmail') as mock_send, \
             patch('campaigns.tasks._execute_non_email_step') as mock_non_email:
            send_email_step(str(clead.id), str(step1.id))
            send_email_step(str(clead.id), str(non_email_step.id))

        mock_send.assert_not_called()
        mock_non_email.assert_not_called()
        clead.refresh_from_db()
        self.assertEqual(clead.current_step_id, step3.id)

    def test_failed_send_releases_claim_and_reschedules(self):
        _, step, clead = self._create_enrolled_email_lead('fail@claim.test')

        with patch('campaigns.tasks.send_gmail', side_effect=RuntimeError('SMTP timeout')):
            send_email_step(str(clead.id), str(step.id))

        clead.refresh_from_db()
        self.assertEqual(clead.status, 'ACTIVE')
        self.assertIsNone(clead.sending_claimed_at)
        self.assertIsNone(clead.sending_claim_token)
        self.assertIsNotNone(clead.next_execution_time)
        self.assertGreater(clead.next_execution_time, timezone.now())

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_dispatch_token_is_single_use_across_duplicate_worker_deliveries(self):
        campaign, step, clead = self._create_enrolled_email_lead('dup-delivery@claim.test')
        with patch('campaigns.tasks.send_email_step.delay') as mocked_delay:
            self.assertEqual(process_active_leads_once(campaign_id=campaign.id), 1)
        dispatch_token = mocked_delay.call_args.kwargs['claim_token']

        nested_ran = {'done': False}

        def slow_personalize(subject, body, lead):
            if not nested_ran['done']:
                nested_ran['done'] = True
                # Simulate Celery redelivering the exact same queued task concurrently.
                send_email_step(str(clead.id), str(step.id), claim_token=dispatch_token)
            return subject, body

        with patch('campaigns.tasks.personalize_email', side_effect=slow_personalize), \
             patch('campaigns.tasks.send_gmail', return_value='msg-single-use') as mock_send:
            send_email_step(str(clead.id), str(step.id), claim_token=dispatch_token)

        mock_send.assert_called_once()

    @override_settings(CELERY_TASK_ALWAYS_EAGER=False)
    def test_delayed_queued_task_remains_executable_after_lease_recovery(self):
        from campaigns.tasks import SEND_CLAIM_LEASE_SECONDS

        campaign, step, clead = self._create_enrolled_email_lead('delayed-queue@claim.test')
        t0 = timezone.now()
        with patch('campaigns.tasks.send_email_step.delay') as mocked_delay:
            self.assertEqual(process_active_leads_once(now=t0, campaign_id=campaign.id), 1)
            original_token = mocked_delay.call_args.kwargs['claim_token']

            # Queue lags past the lease TTL; scheduler re-dispatches with stable per-step token.
            t1 = t0 + timedelta(seconds=SEND_CLAIM_LEASE_SECONDS + 15)
            self.assertEqual(process_active_leads_once(now=t1, campaign_id=campaign.id), 1)
            recovery_token = mocked_delay.call_args.kwargs['claim_token']

        self.assertEqual(original_token, recovery_token)

        # Original delayed task reaches a worker first -> executes and sends once.
        with patch('campaigns.tasks.send_gmail', return_value='msg-delayed-ok') as mock_send:
            send_email_step(str(clead.id), str(step.id), claim_token=original_token)
            # Recovery duplicate arrives later -> rejected cleanly.
            send_email_step(str(clead.id), str(step.id), claim_token=recovery_token)
        mock_send.assert_called_once()

    def test_expired_worker_aborts_before_provider_after_lease_takeover(self):
        _, step, clead = self._create_enrolled_email_lead('takeover@claim.test')

        def slow_personalize_with_takeover(subject, body, lead):
            # Another worker took over the lease while personalization was slow.
            CampaignLead.objects.all_tenants().filter(pk=clead.pk).update(
                sending_claimed_at=timezone.now(),
                sending_claim_token='run:replacement-worker-token',
            )
            return subject, body

        with patch('campaigns.tasks.personalize_email', side_effect=slow_personalize_with_takeover), \
             patch('campaigns.tasks.send_gmail', return_value='msg-should-not-send') as mock_send:
            send_email_step(str(clead.id), str(step.id))

        mock_send.assert_not_called()
        clead.refresh_from_db()
        # Replacement worker's claim must remain untouched.
        self.assertEqual(clead.sending_claim_token, 'run:replacement-worker-token')
        self.assertEqual(clead.status, 'ACTIVE')

    def test_post_send_db_write_failure_retains_claim_to_prevent_immediate_resend(self):
        campaign, step, clead = self._create_enrolled_email_lead('post-write-fail@claim.test')

        with patch('campaigns.tasks.send_gmail', return_value='msg-accepted') as mock_send, \
             patch('campaigns.tasks._advance_to_next_step', side_effect=RuntimeError('db write failed')):
            send_email_step(str(clead.id), str(step.id))
            mock_send.assert_called_once()

            clead.refresh_from_db()
            self.assertIsNotNone(clead.sending_claimed_at)
            self.assertIsNotNone(clead.sending_claim_token)

            # Immediate next scheduler tick must NOT resend the already-accepted step.
            processed = process_active_leads_once(campaign_id=campaign.id)
            self.assertEqual(processed, 0)
            mock_send.assert_called_once()


class FakeImapInbox:
    """An IMAP inbox of unread messages that answers SEARCH by header, as RFC 3501 describes."""

    def __init__(self, messages, search_status='OK'):
        self.messages = messages
        self.search_status = search_status
        self.fetched = []
        self.empty_uids = set()
        self.close = MagicMock()
        self.logout = MagicMock()

    def select(self, mailbox):
        return 'OK', [str(len(self.messages)).encode()]

    def uid(self, command, *args):
        if command == 'search':
            self.criteria = ' '.join(args[1:])
            keys = re.findall(r'(FROM|SUBJECT) "([^"]*)"', self.criteria)
            hits = [
                uid for uid, raw in self.messages.items()
                if not keys or any(
                    text.lower() in str(message_from_bytes(raw).get(header, '')).lower() for header, text in keys
                )
            ]
            return self.search_status, [' '.join(hits).encode()]
        uid, parts = args
        self.fetched.append((uid, parts))
        if uid in self.empty_uids:
            return 'OK', [None]
        return 'OK', [(f'{uid} (UID {uid} BODY[] {{0}}'.encode(), self.messages[uid]), b')']


class FindImapBounceCandidatesTests(SimpleTestCase):
    account = MagicMock(email_address='sender@acme.test')
    ordinary = b'From: friend@acme.test\r\nSubject: Lunch\r\n\r\nHello\r\n'

    @staticmethod
    def bounce(recipient, sender='MAILER-DAEMON@mx.test', subject='Undelivered Mail Returned to Sender'):
        return (
            f'From: {sender}\r\nSubject: {subject}\r\nX-Failed-Recipients: {recipient}\r\n\r\nFailed\r\n'
        ).encode()

    def find(self, inbox, **kwargs):
        with patch('campaigns.mailbox_service._connect_imap', return_value=inbox):
            return find_imap_bounce_candidates(self.account, **kwargs)

    def test_finds_old_bounce_behind_ordinary_unread_mail_without_downloading_it(self):
        messages = {'1': self.bounce('gone@acme.test')}
        messages.update({str(uid): self.ordinary for uid in range(2, 42)})
        inbox = FakeImapInbox(messages)

        found = self.find(inbox)

        self.assertEqual([item['message_id'] for item in found], ['1'])
        self.assertEqual(found[0]['failed_recipients'], ['gone@acme.test'])
        # Only the bounce is downloaded, and PEEK keeps it unread.
        self.assertEqual(inbox.fetched, [('1', '(BODY.PEEK[])')])
        inbox.logout.assert_called_once()

    def test_matches_every_bounce_keyword(self):
        by_subject = [{'sender': 'mx@mx.test', 'subject': keyword.title()} for keyword in BOUNCE_SUBJECT_KEYWORDS]
        by_sender = [{'sender': f'{keyword}@mx.test', 'subject': 'Hi'} for keyword in BOUNCE_FROM_KEYWORDS]
        for fields in by_subject + by_sender:
            with self.subTest(**fields):
                found = self.find(FakeImapInbox({'7': self.bounce('gone@acme.test', **fields)}))
                self.assertEqual([item['message_id'] for item in found], ['7'])

    def test_search_joins_all_keywords_with_prefix_or(self):
        inbox = FakeImapInbox({})
        self.find(inbox)
        # IMAP reads adjacent keys as AND, so n keywords need exactly n - 1 leading ORs.
        joins = len(BOUNCE_SUBJECT_KEYWORDS) + len(BOUNCE_FROM_KEYWORDS) - 1
        self.assertTrue(inbox.criteria.startswith('UNSEEN ' + 'OR ' * joins + 'SUBJECT "'), inbox.criteria)

    def test_max_results_limits_bounces_to_the_newest(self):
        inbox = FakeImapInbox({str(uid): self.bounce(f'gone-{uid}@acme.test') for uid in range(1, 6)})
        found = self.find(inbox, max_results=2)
        self.assertEqual([item['message_id'] for item in found], ['4', '5'])

    def test_unusable_newer_matches_do_not_hide_an_older_bounce(self):
        # An empty body is skipped on every poll, so it must not use up max_results.
        inbox = FakeImapInbox({str(uid): self.bounce(f'gone-{uid}@acme.test') for uid in range(1, 5)})
        inbox.empty_uids = {'3', '4'}
        found = self.find(inbox, max_results=2)
        self.assertEqual([item['message_id'] for item in found], ['1', '2'])

    def test_rejected_search_is_logged(self):
        inbox = FakeImapInbox({'1': self.bounce('gone@acme.test')}, search_status='NO')
        with self.assertLogs('campaigns.mailbox_service', 'WARNING'):
            self.assertEqual(self.find(inbox), [])
        self.assertEqual(inbox.fetched, [])


class CustomMailboxRolePermissionTests(APITestCase):
    ENDPOINT = '/api/v1/connected-accounts/'
    TEST_ENDPOINT = '/api/v1/connected-accounts/test-connection/'

    def setUp(self):
        self.org = Organization.objects.create(name='Role Test Org')
        self.other_org = Organization.objects.create(name='Other Role Org')
        self.admin = User.objects.create_user(
            email='admin@role.test',
            password='StrongPassword123!',
            organization=self.org,
            role=User.ROLE_ADMIN,
            is_email_verified=True,
        )
        self.manager = User.objects.create_user(
            email='manager@role.test',
            password='StrongPassword123!',
            organization=self.org,
            role=User.ROLE_MANAGER,
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            email='member@role.test',
            password='StrongPassword123!',
            organization=self.org,
            role=User.ROLE_MEMBER,
            is_email_verified=True,
        )
        self.unverified_manager = User.objects.create_user(
            email='unverified-mgr@role.test',
            password='StrongPassword123!',
            organization=self.org,
            role=User.ROLE_MANAGER,
            is_email_verified=False,
        )
        self.other_admin = User.objects.create_user(
            email='admin@other.test',
            password='StrongPassword123!',
            organization=self.other_org,
            role=User.ROLE_ADMIN,
            is_email_verified=True,
        )
        self.member_owned = ConnectedEmailAccount.objects.create(
            email_address='member-owned@role.test',
            organization=self.org,
            connected_by=self.member,
            provider='GOOGLE',
            access_token='tok',
        )
        self.manager_owned = ConnectedEmailAccount.objects.create(
            email_address='manager-owned@role.test',
            organization=self.org,
            connected_by=self.manager,
            provider='CUSTOM',
            smtp_host='smtp.role.test',
            smtp_port=587,
            smtp_password='secret',
            imap_host='imap.role.test',
            imap_port=993,
            imap_password='secret',
        )
        self.other_org_account = ConnectedEmailAccount.objects.create(
            email_address='other-org@other.test',
            organization=self.other_org,
            connected_by=self.other_admin,
            provider='CUSTOM',
            smtp_host='smtp.other.test',
            smtp_port=587,
            smtp_password='secret',
            imap_host='imap.other.test',
            imap_port=993,
            imap_password='secret',
        )

    def _mailbox_payload(self, email_address='custom@role.test'):
        return {
            'email_address': email_address,
            'smtp_host': 'smtp.role.test',
            'smtp_port': 587,
            'smtp_password': 'smtp-secret-password',
            'imap_host': 'imap.role.test',
            'imap_port': 993,
            'imap_password': 'imap-secret-password',
        }

    def test_member_cannot_create_or_test_custom_mailbox_but_can_list_and_delete_owned(self):
        self.client.force_authenticate(self.member)

        post_res = self.client.post(self.ENDPOINT, self._mailbox_payload('member-new@role.test'), format='json')
        self.assertEqual(post_res.status_code, 403)
        self.assertFalse(
            ConnectedEmailAccount._default_manager.filter(
                organization=self.org,
                email_address='member-new@role.test',
            ).exists()
        )

        test_res = self.client.post(self.TEST_ENDPOINT, self._mailbox_payload(), format='json')
        self.assertEqual(test_res.status_code, 403)

        list_res = self.client.get(self.ENDPOINT)
        self.assertEqual(list_res.status_code, 200)
        self.assertEqual([item['email'] for item in list_res.data], ['member-owned@role.test'])

        other_del = self.client.delete(f'{self.ENDPOINT}{self.manager_owned.pk}/')
        self.assertEqual(other_del.status_code, 403)

        own_del = self.client.delete(f'{self.ENDPOINT}{self.member_owned.pk}/')
        self.assertEqual(own_del.status_code, 204)

    def test_manager_and_admin_can_create_and_test_custom_mailbox(self):
        from unittest.mock import MagicMock, patch

        for actor, email in ((self.manager, 'mgr-custom@role.test'), (self.admin, 'adm-custom@role.test')):
            with self.subTest(role=actor.role):
                self.client.force_authenticate(actor)
                with patch('campaigns.google_auth_views.validate_public_mail_host', return_value=None):
                    create_res = self.client.post(self.ENDPOINT, self._mailbox_payload(email), format='json')
                self.assertEqual(create_res.status_code, 201)
                self.assertEqual(create_res.data['email'], email)

                with patch('campaigns.views._validate_public_mail_host', return_value=None), \
                     patch('campaigns.mailbox_service._connect_smtp', return_value=MagicMock()), \
                     patch('campaigns.mailbox_service._connect_imap', return_value=MagicMock()):
                    test_res = self.client.post(self.TEST_ENDPOINT, self._mailbox_payload(email), format='json')
                self.assertEqual(test_res.status_code, 200)
                self.assertTrue(test_res.data['ok'])

    def test_unverified_manager_and_cross_org_access_denied(self):
        self.client.force_authenticate(self.unverified_manager)
        unverified_res = self.client.post(self.ENDPOINT, self._mailbox_payload('unv@role.test'), format='json')
        self.assertEqual(unverified_res.status_code, 403)

        self.client.force_authenticate(self.admin)
        cross_del = self.client.delete(f'{self.ENDPOINT}{self.other_org_account.pk}/')
        self.assertEqual(cross_del.status_code, 404)
        self.assertTrue(
            ConnectedEmailAccount._default_manager.filter(pk=self.other_org_account.pk).exists()
        )


class EmailRenderingUrlParenthesesTests(SimpleTestCase):
    def _render(self, body):
        html_body, text_body = build_email_bodies(plain_text_to_html(body))
        soup = BeautifulSoup(html_body, 'html.parser')
        links = soup.find_all('a')
        return html_body, text_body, soup, links

    def test_balanced_unmatched_and_trailing_punctuation_cases(self):
        cases = (
            (
                'normal url',
                'Visit https://example.org/page now',
                'https://example.org/page',
                'Visit https://example.org/page now',
            ),
            (
                'wikipedia exact regression',
                'Read https://en.wikipedia.org/wiki/Python_(programming_language).',
                'https://en.wikipedia.org/wiki/Python_(programming_language)',
                'Read https://en.wikipedia.org/wiki/Python_(programming_language).',
            ),
            (
                'balanced parens',
                'See https://example.org/page(foo)',
                'https://example.org/page(foo)',
                'See https://example.org/page(foo)',
            ),
            (
                'nested balanced parens',
                'See https://example.org/page(foo(bar))',
                'https://example.org/page(foo(bar))',
                'See https://example.org/page(foo(bar))',
            ),
            (
                'unmatched closing paren',
                'See https://example.org/page)',
                'https://example.org/page',
                'See https://example.org/page)',
            ),
            (
                'extra closing paren',
                'See https://example.org/page(foo))',
                'https://example.org/page(foo)',
                'See https://example.org/page(foo))',
            ),
            (
                'trailing period',
                'See https://example.org/page.',
                'https://example.org/page',
                'See https://example.org/page.',
            ),
            (
                'balanced parens with period',
                'See https://example.org/page(foo).',
                'https://example.org/page(foo)',
                'See https://example.org/page(foo).',
            ),
            (
                'extra paren with period',
                'See https://example.org/page(foo)).',
                'https://example.org/page(foo)',
                'See https://example.org/page(foo)).',
            ),
            (
                'surrounding sentence parens',
                '(https://example.org/page).',
                'https://example.org/page',
                '(https://example.org/page).',
            ),
            (
                'surrounding sentence parens around balanced url',
                '(see https://en.wikipedia.org/wiki/Python_(programming_language))',
                'https://en.wikipedia.org/wiki/Python_(programming_language)',
                '(see https://en.wikipedia.org/wiki/Python_(programming_language))',
            ),
            (
                'balanced parens with comma',
                'See https://example.org/page(foo), next',
                'https://example.org/page(foo)',
                'See https://example.org/page(foo), next',
            ),
            (
                'other trailing sentence punctuation',
                'Check https://example.org/page(foo);:!?]}',
                'https://example.org/page(foo)',
                'Check https://example.org/page(foo);:!?]}',
            ),
            (
                'interleaved punctuation and unmatched paren',
                'See https://example.org/page(foo).)',
                'https://example.org/page(foo)',
                'See https://example.org/page(foo).)',
            ),
        )
        for name, body, expected_url, expected_text in cases:
            with self.subTest(case=name):
                _, text_body, soup, links = self._render(body)
                self.assertEqual(len(links), 1)
                self.assertEqual(links[0]['href'], expected_url)
                self.assertEqual(links[0].get_text(), expected_url)
                self.assertEqual(soup.get_text(), body)
                self.assertEqual(text_body, expected_text)

    def test_balanced_parens_with_query_ampersand_keeps_escaping(self):
        body = 'Read https://example.org/wiki/Python_(lang)?a=1&b=2.'
        html_body, text_body, _, links = self._render(body)
        expected_url = 'https://example.org/wiki/Python_(lang)?a=1&b=2'
        self.assertIn('href="https://example.org/wiki/Python_(lang)?a=1&amp;b=2"', html_body)
        self.assertEqual(links[0]['href'], expected_url)
        self.assertEqual(links[0].get_text(), expected_url)
        self.assertEqual(text_body, body)

    def test_existing_html_body_is_left_unchanged(self):
        raw_html = '<p>Read <a href="https://en.wikipedia.org/wiki/Python_(programming_language)">Python</a>.</p>'
        self.assertEqual(plain_text_to_html(raw_html), raw_html)
        html_body, text_body = build_email_bodies(raw_html)
        self.assertEqual(html_body, raw_html)
        self.assertEqual(
            text_body,
            'Read Python (https://en.wikipedia.org/wiki/Python_(programming_language)).',
        )
