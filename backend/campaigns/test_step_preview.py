from base64 import urlsafe_b64decode
from email import message_from_bytes, message_from_string
from email.mime.message import MIMEMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from campaigns.email_rendering import is_test_message_id
from campaigns.gmail_service import is_test_bounce, send_gmail
from campaigns.mailbox_service import send_smtp_email
from campaigns.models import (
    Campaign, CampaignLead, ConnectedEmailAccount, DailySendCount,
    MailboxDailySendCount, SequenceStep,
)
from campaigns.tasks import check_imap_bounces
from leads.models import Lead
from tenants.models import Organization
from users.models import User


@override_settings(AI_PROVIDER='none', WEBHOOK_SECRET='test-webhook-secret')
class StepPreviewAPITests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.org = Organization.objects.create(name='Preview Org')
        cls.other_org = Organization.objects.create(name='Other Org')
        cls.manager = User.objects.create_user(
            email='manager@preview.test', organization=cls.org, role=User.ROLE_MANAGER,
        )
        cls.admin = User.objects.create_user(
            email='admin@preview.test', organization=cls.org, role=User.ROLE_ADMIN,
        )
        cls.member = User.objects.create_user(
            email='member@preview.test', organization=cls.org, role=User.ROLE_MEMBER,
        )
        cls.account = ConnectedEmailAccount.objects.create(
            email_address='sender@preview.test', organization=cls.org,
            connected_by=cls.manager, provider='GOOGLE',
        )
        cls.campaign = Campaign.objects.create(
            name='Preview campaign', organization=cls.org, connected_account=cls.account,
            settings={'track_clicks': True, 'track_opens': True},
        )
        cls.step = SequenceStep.objects.create(
            campaign=cls.campaign, organization=cls.org, channel_type='EMAIL', step_order=1,
            template_subject="Hello {{ firstName || 'friend' }}",
            template_body="Hi {{first_name}}, from {{ company | default: 'your team' }}.\n\n{{ icebreaker || 'Nice to meet you' }}",
        )
        # Deliberately include an existing enrollment using the manager's own
        # address. Preview/test send must not touch it or its counters.
        cls.lead = Lead.objects.create(organization=cls.org, email=cls.manager.email)
        cls.enrollment = CampaignLead.objects.create(
            campaign=cls.campaign, organization=cls.org, lead=cls.lead,
            status='ACTIVE', current_step=cls.step, next_execution_time=timezone.now(),
            last_sent_message_id='real-message-id',
        )
        cls.daily = DailySendCount.objects.create(organization=cls.org, date=timezone.now().date(), count=9)
        cls.mailbox_daily = MailboxDailySendCount.objects.create(
            mailbox=cls.account, date=timezone.now().date(), count=3,
        )
        cls.other_campaign = Campaign.objects.create(name='Other campaign', organization=cls.other_org)
        cls.other_step = SequenceStep.objects.create(
            campaign=cls.other_campaign, organization=cls.other_org,
            channel_type='EMAIL', step_order=1, template_subject='Foreign subject',
        )

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client.force_authenticate(self.manager)

    def call(self, action='preview-step', *, campaign=None, step=None, **extra):
        return self.client.post(
            f'/api/v1/campaigns/{(campaign or self.campaign).pk}/{action}/',
            {'step_id': str((step or self.step).pk), **extra},
            format='json',
        )

    def state(self):
        return {
            'campaigns': list(Campaign.objects.order_by('pk').values()),
            'steps': list(SequenceStep.objects.order_by('pk').values()),
            'leads': list(Lead.objects.order_by('pk').values()),
            'enrollments': list(CampaignLead.objects.order_by('pk').values()),
            'daily': list(DailySendCount.objects.order_by('pk').values()),
            'mailbox_daily': list(MailboxDailySendCount.objects.order_by('pk').values()),
        }

    @patch('campaigns.step_preview.send_gmail')
    @patch('campaigns.step_preview.send_smtp_email')
    @patch('campaigns.ai.ai_is_configured', side_effect=AssertionError('AI should not be called'))
    def test_preview_is_deterministic_and_read_only(self, _ai, smtp, gmail):
        before = self.state()
        response = self.call(sample_lead={
            'first_name': '', 'company': '',
            'email': 'sample@example.test', 'custom_variables': {'Icebreaker': 'Great work!'},
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['subject'], '[TEST] Hello friend')
        self.assertIn('your team', response.data['text'])
        self.assertIn('Great work!', response.data['text'])
        self.assertEqual(response.data['recipient'], self.manager.email)
        self.assertEqual(response.data['sender'], self.account.email_address)
        self.assertTrue(response.data['can_send'])
        self.assertEqual(len(response.data['preview_digest']), 64)
        self.assertNotIn('/api/v1/opens/track/', response.data['html'])
        self.assertNotIn('/api/v1/unsubscribe/', response.data['html'])
        self.assertEqual(self.state(), before)
        gmail.assert_not_called()
        smtp.assert_not_called()

    def test_preview_default_values_and_html_safety(self):
        self.step.template_subject = 'Hello {{firstName}}\r\nBcc: wrong@example.test'
        self.step.template_body = '<p>Hello {{company}}</p><script>alert(1)</script><img src="https://tracker.test/pixel" onerror="alert(1)"><a href="https://example.test">Link</a><div style="color:red; background-image: url(\'https://tracker.test/bg?a=1;b=2\'); /* keep;comment */ background-color:blue; width: expression(alert(1))">Styled</div>'
        self.step.save(update_fields=['template_subject', 'template_body'])
        response = self.call()
        self.assertEqual(response.status_code, 200)
        self.assertIn('Alex', response.data['subject'])
        self.assertNotIn('\n', response.data['subject'])
        self.assertNotIn('\r', response.data['subject'])
        self.assertIn('Example Company', response.data['text'])
        safe_html = response.data['preview_html']
        for unsafe in ('<script', 'onerror', 'src=', 'href=', 'tracker.test', 'url(', 'expression(', 'b=2'):
            self.assertNotIn(unsafe, safe_html)
        self.assertIn('color:red', safe_html)
        self.assertIn('background-color:blue', safe_html)

    @patch('campaigns.step_preview.send_gmail', return_value='test-message-id')
    def test_test_send_gmail_uses_verified_caller_and_never_updates_stats(self, gmail):
        before = self.state()
        sample = {'first_name': 'Casey', 'company': 'Sample Company', 'email': 'not-recipient@example.test'}
        preview = self.call(sample_lead=sample).data
        response = self.call('test-send', sample_lead=sample, preview_digest=preview['preview_digest'])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['recipient'], self.manager.email)
        gmail.assert_called_once_with(
            self.account, self.manager.email, preview['subject'], preview['html'], is_test=True,
        )
        self.assertEqual(self.state(), before)

    @patch('campaigns.step_preview.send_smtp_email', return_value='test-smtp-id')
    def test_test_send_custom_smtp(self, smtp):
        self.account.provider = 'CUSTOM'
        self.account.save(update_fields=['provider'])
        before = self.state()
        result = self.call('test-send')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(smtp.call_args.args[1], self.manager.email)
        self.assertTrue(smtp.call_args.kwargs['is_test'])
        self.assertEqual(self.state(), before)

    @patch('campaigns.step_preview.send_gmail')
    def test_rejects_arbitrary_recipients_and_headers(self, gmail):
        for field in ('recipient', 'to_email', 'email', 'cc', 'bcc', 'sender'):
            with self.subTest(field=field):
                cache.clear()  # Exercise input validation independently of the send throttle.
                response = self.call('test-send', **{field: 'external@example.test'})
                self.assertEqual(response.status_code, 400)
        gmail.assert_not_called()

    @patch('campaigns.step_preview.send_gmail')
    def test_permissions_for_both_actions(self, gmail):
        unverified = User.objects.create_user(
            email='unverified@preview.test', organization=self.org,
            role='MANAGER', is_email_verified=False,
        )
        inactive = User.objects.create_user(
            email='inactive@preview.test', organization=self.org,
            role='ADMIN', is_active=False,
        )
        for user, code in ((None, 401), (self.member, 403), (unverified, 403), (inactive, 403)):
            self.client.force_authenticate(user)
            for action in ('preview-step', 'test-send'):
                with self.subTest(user=user, action=action):
                    self.assertEqual(self.call(action).status_code, code)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.call().status_code, 200)
        gmail.assert_not_called()

    @patch('campaigns.step_preview.send_gmail')
    def test_cross_tenant_and_cross_campaign_step_rejected(self, gmail):
        local_campaign = Campaign.objects.create(name='Another local campaign', organization=self.org)
        local_step = SequenceStep.objects.create(
            campaign=local_campaign, organization=self.org, step_order=1, channel_type='EMAIL',
        )
        for action in ('preview-step', 'test-send'):
            self.assertEqual(self.call(action, campaign=self.other_campaign, step=self.other_step).status_code, 404)
            self.assertEqual(self.call(action, step=self.other_step).status_code, 404)
            self.assertEqual(self.call(action, step=local_step).status_code, 404)
            self.assertEqual(self.call(action, step_id=str(uuid4())).status_code, 404)
            self.assertEqual(self.call(action, step_id='bad-uuid').status_code, 400)
        gmail.assert_not_called()

    def test_non_email_steps_and_bad_sample_data(self):
        self.step.channel_type = 'WAIT'
        self.step.save(update_fields=['channel_type'])
        self.assertEqual(self.call().status_code, 400)
        self.assertEqual(self.call('test-send').status_code, 400)
        self.step.channel_type = 'EMAIL'
        self.step.save(update_fields=['channel_type'])
        for sample in ({'email': 'bad'}, {'first_name': 'x'*101}, {'custom_variables': {'x': 'y'*501}}, []):
            self.assertEqual(self.call(sample_lead=sample).status_code, 400)

    @patch('campaigns.step_preview.send_gmail')
    def test_preview_without_sender_allowed_but_test_send_requires_owned_sender(self, gmail):
        self.client.force_authenticate(self.admin)  # same org, not owner of the mailbox
        response = self.call()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data['can_send'])
        self.assertEqual(self.call('test-send').status_code, 400)
        self.client.force_authenticate(self.manager)
        self.campaign.connected_account = None
        self.campaign.save(update_fields=['connected_account'])
        self.assertFalse(self.call().data['can_send'])
        self.assertEqual(self.call('test-send').status_code, 400)
        self.campaign.connected_account = self.account
        self.campaign.save(update_fields=['connected_account'])
        self.account.provider = 'MICROSOFT'
        self.account.save(update_fields=['provider'])
        self.assertEqual(self.call('test-send').status_code, 400)
        gmail.assert_not_called()

    @patch('campaigns.step_preview.send_gmail')
    def test_foreign_organization_sender_rejected(self, gmail):
        account = ConnectedEmailAccount.objects.create(
            organization=self.other_org, connected_by=self.manager,
            email_address='foreign@example.test', provider='GOOGLE',
        )
        self.campaign.connected_account = account
        self.campaign.save(update_fields=['connected_account'])
        self.assertFalse(self.call().data['can_send'])
        self.assertEqual(self.call('test-send').status_code, 400)
        gmail.assert_not_called()

    @patch('campaigns.step_preview.send_gmail')
    def test_changed_template_requires_a_new_preview_when_digest_supplied(self, gmail):
        digest = self.call().data['preview_digest']
        self.step.template_body = 'Changed after preview'
        self.step.save(update_fields=['template_body'])
        response = self.call('test-send', preview_digest=digest)
        self.assertEqual(response.status_code, 409)
        gmail.assert_not_called()

    @patch('campaigns.step_preview.send_gmail', side_effect=RuntimeError('secret provider details'))
    def test_transport_failure_is_reported_without_mutation(self, _gmail):
        before = self.state()
        response = self.call('test-send')
        self.assertEqual(response.status_code, 502)
        self.assertNotIn('secret provider details', str(response.data))
        self.assertEqual(self.state(), before)

    @patch('campaigns.step_preview.send_gmail', return_value='test-id')
    def test_separate_test_send_rate_limit(self, gmail):
        for _ in range(5):
            self.assertEqual(self.call('test-send').status_code, 200)
        self.assertEqual(self.call('test-send').status_code, 429)
        self.assertEqual(gmail.call_count, 5)
        self.assertEqual(self.daily.count, 9)

    def test_marked_test_webhooks_do_not_update_real_enrollment(self):
        before = self.state()
        for marker in (
            {'subject': '[TEST] Sample'},
            {'message_id': '<123.leadorbit-test@preview.test>'},
        ):
            response = self.client.post('/api/v1/webhooks/email/', {
                'event': 'bounce', 'email': self.manager.email, **marker,
            }, format='json', HTTP_X_WEBHOOK_SECRET='test-webhook-secret')
            self.assertEqual(response.status_code, 200)
        self.assertEqual(self.state(), before)

    @override_settings(ENABLE_AUTO_BOUNCE_DETECTION=True)
    @patch('campaigns.tasks.mark_gmail_message_as_read')
    @patch('campaigns.tasks.find_gmail_bounce_candidates')
    def test_marked_bounces_do_not_update_real_enrollment(self, candidates, mark_read):
        candidates.return_value = [{
            'message_id': 'test-bounce', 'failed_recipients': [self.manager.email], 'is_test': True,
        }]
        before = self.state()
        check_imap_bounces()
        mark_read.assert_called_once_with(self.account, 'test-bounce')
        self.assertEqual(self.state(), before)


class TestEmailTransportTests(SimpleTestCase):
    @patch('campaigns.gmail_service._build_service')
    def test_gmail_sets_test_mime_header_and_message_id_without_tracking(self, build):
        account = MagicMock(email_address='sender@example.test')
        service = build.return_value
        service.users.return_value.messages.return_value.send.return_value.execute.return_value = {'id': 'gmail-test'}
        self.assertEqual(send_gmail(account, 'owner@example.test', '[TEST] Subject', '<p>Hello</p>', is_test=True), 'gmail-test')
        raw = service.users.return_value.messages.return_value.send.call_args.kwargs['body']['raw']
        message = message_from_bytes(urlsafe_b64decode(raw))
        self.assertEqual(message['X-LeadOrbit-Test'], '1')
        self.assertTrue(is_test_message_id(message['Message-ID']))
        for header in ('List-Unsubscribe', 'References', 'In-Reply-To'):
            self.assertIsNone(message[header])

    @patch('campaigns.mailbox_service._connect_smtp')
    def test_smtp_test_header_and_exact_recipient(self, connect):
        account = MagicMock(email_address='sender@example.test')
        msg_id = send_smtp_email(account, 'owner@example.test', '[TEST] Subject', '<p>Hello</p>', is_test=True)
        sender, recipients, raw = connect.return_value.sendmail.call_args.args
        message = message_from_string(raw)
        self.assertEqual(sender, account.email_address)
        self.assertEqual(recipients, ['owner@example.test'])
        self.assertEqual(message['X-LeadOrbit-Test'], '1')
        self.assertTrue(is_test_message_id(msg_id))
        self.assertIsNone(message['List-Unsubscribe'])
        self.assertIsNone(message['References'])

    def test_test_bounce_marker_recognized_in_attached_original_and_quoted_headers(self):
        original = MIMEText('Test message')
        original['X-LeadOrbit-Test'] = '1'
        original['Subject'] = '[TEST] Sample'
        bounce = MIMEMultipart()
        bounce.attach(MIMEText('Delivery failed'))
        bounce.attach(MIMEMessage(original))
        self.assertTrue(is_test_bounce(bounce))
        self.assertTrue(is_test_bounce(MIMEText('Original-Message-ID: <123.leadorbit-test@preview.test>')))
        self.assertFalse(is_test_bounce(MIMEText('Delivery failed for regular campaign')))

    @patch('campaigns.mailbox_service._connect_smtp')
    def test_reply_and_unsubscribe_headers_strip_crlf_and_blank_references(self, connect):
        account = MagicMock(email_address='sender@example.test')
        send_smtp_email(
            account,
            'lead@example.test',
            'Follow up',
            '<p>Hi</p>',
            unsubscribe_url='https://example.test/unsub\r\nBcc: injected@example.test',
            references=['', '   ', '<msg-1@example.test\r\nX-Injected: yes>'],
        )
        _, _, raw = connect.return_value.sendmail.call_args.args
        message = message_from_string(raw)
        self.assertIsNone(message['Bcc'])
        self.assertIsNone(message['X-Injected'])
        self.assertNotIn('\r', message['List-Unsubscribe'])
        self.assertNotIn('\n', message['List-Unsubscribe'])
        self.assertNotIn('\r', message['In-Reply-To'])
        self.assertNotIn('\n', message['References'])
