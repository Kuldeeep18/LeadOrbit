from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from campaigns.models import Campaign, CampaignLead
from campaigns.tasks import MAX_PROCESSED_REPLY_IDS, _process_gmail_reply
from leads.models import Lead
from tenants.models import Organization


class ReplyClaimTests(TransactionTestCase):
    def setUp(self):
        org = Organization.objects.create(name='Reply claim test')
        campaign = Campaign.objects.create(organization=org, name='Test', status='ACTIVE')
        lead = Lead.objects.create(organization=org, email='reader@example.test')
        self.enrollment = CampaignLead.objects.create(
            organization=org, campaign=campaign, lead=lead, status='ACTIVE',
        )

    def test_classification_runs_outside_transaction_and_overlapping_poll_skips(self):
        def classify(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            self.assertFalse(_process_gmail_reply(self.enrollment.pk, 'reply-1', 'Hello', timezone.now()))
            return {'category': 'OTHER'}

        with patch('campaigns.tasks.analyze_reply', side_effect=classify) as analyze:
            self.assertTrue(_process_gmail_reply(self.enrollment.pk, 'reply-1', 'Hello', timezone.now()))
            analyze.assert_called_once()
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.reply_classification, 'OTHER')
        self.assertEqual(self.enrollment.processed_reply_ids, ['reply-1'])
        self.assertEqual(self.enrollment.reply_processing_claim, {})

    def test_failed_classification_releases_claim_for_retry(self):
        with patch('campaigns.tasks.analyze_reply', side_effect=RuntimeError('temporary failure')):
            with self.assertRaises(RuntimeError):
                _process_gmail_reply(self.enrollment.pk, 'reply-1', 'Hello', timezone.now())
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.reply_processing_claim, {})
        self.assertEqual(self.enrollment.processed_reply_ids, [])
        with patch('campaigns.tasks.analyze_reply', return_value={'category': 'OTHER'}):
            self.assertTrue(_process_gmail_reply(self.enrollment.pk, 'reply-1', 'Hello', timezone.now()))

    def test_processed_ids_are_bounded(self):
        self.enrollment.processed_reply_ids = [str(i) for i in range(MAX_PROCESSED_REPLY_IDS)]
        self.enrollment.save(update_fields=['processed_reply_ids'])
        with patch('campaigns.tasks.analyze_reply', return_value={'category': 'OTHER'}):
            _process_gmail_reply(self.enrollment.pk, 'new', 'Hello', timezone.now())
        self.enrollment.refresh_from_db()
        self.assertEqual(len(self.enrollment.processed_reply_ids), MAX_PROCESSED_REPLY_IDS)
        self.assertEqual(self.enrollment.processed_reply_ids[-1], 'new')

    def test_expired_claim_preserves_old_reply_before_new_arrival(self):
        now = timezone.now()
        self.enrollment.pending_reply_queue = [{'id': 'old', 'text': 'Unsubscribe', 'at': now.isoformat()}]
        self.enrollment.reply_processing_claim = {'token': 'stale', 'reply_id': 'old', 'expires_at': 0}
        self.enrollment.save(update_fields=['pending_reply_queue', 'reply_processing_claim'])
        with patch('campaigns.tasks.analyze_reply', return_value={'category': 'UNSUBSCRIBE'}):
            self.assertTrue(_process_gmail_reply(self.enrollment.pk, 'new', 'Hello', now))
        self.enrollment.refresh_from_db()
        self.enrollment.lead.refresh_from_db()
        self.assertTrue(self.enrollment.lead.global_unsubscribe)
        self.assertEqual(self.enrollment.processed_reply_ids, ['old'])
        self.assertEqual([item['id'] for item in self.enrollment.pending_reply_queue], ['new'])
        with patch('campaigns.tasks.analyze_reply', return_value={'category': 'OTHER'}):
            self.assertTrue(_process_gmail_reply(self.enrollment.pk))
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.processed_reply_ids, ['old', 'new'])

    def test_replied_during_classification_keeps_opt_out_without_resuming(self):
        def classify(*args, **kwargs):
            CampaignLead.objects.filter(pk=self.enrollment.pk).update(status='REPLIED', next_execution_time=None)
            return {'category': 'UNSUBSCRIBE'}

        with patch('campaigns.tasks.analyze_reply', side_effect=classify):
            self.assertTrue(_process_gmail_reply(self.enrollment.pk, 'optout', 'Unsubscribe', timezone.now()))
        self.enrollment.refresh_from_db()
        self.enrollment.lead.refresh_from_db()
        self.assertEqual(self.enrollment.status, 'REPLIED')
        self.assertIsNone(self.enrollment.next_execution_time)
        self.assertTrue(self.enrollment.lead.global_unsubscribe)
        self.assertEqual(self.enrollment.reply_classification, 'UNSUBSCRIBE')
        self.assertEqual(self.enrollment.processed_reply_ids, ['optout'])

    def test_replied_during_ooo_classification_does_not_schedule_resume(self):
        def classify(*args, **kwargs):
            CampaignLead.objects.filter(pk=self.enrollment.pk).update(status='REPLIED')
            return {'category': 'OUT_OF_OFFICE'}

        with patch('campaigns.tasks.analyze_reply', side_effect=classify), patch(
            'campaigns.tasks.resume_ooo_paused_lead.apply_async'
        ) as resume:
            self.assertTrue(_process_gmail_reply(self.enrollment.pk, 'ooo', 'Away', timezone.now()))
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.status, 'REPLIED')
        self.assertIsNone(self.enrollment.reply_classification)
        resume.assert_not_called()

    def test_failed_reply_is_retried_without_gmail_returning_it(self):
        with patch('campaigns.tasks.analyze_reply', side_effect=RuntimeError('temporary failure')):
            with self.assertRaises(RuntimeError):
                _process_gmail_reply(self.enrollment.pk, 'old', 'Unsubscribe', timezone.now())
        self.enrollment.refresh_from_db()
        self.assertEqual(self.enrollment.pending_reply_queue[0]['id'], 'old')
        with patch('campaigns.tasks.analyze_reply', return_value={'category': 'UNSUBSCRIBE'}):
            self.assertTrue(_process_gmail_reply(self.enrollment.pk))
        self.enrollment.refresh_from_db()
        self.enrollment.lead.refresh_from_db()
        self.assertTrue(self.enrollment.lead.global_unsubscribe)
        self.assertEqual(self.enrollment.pending_reply_queue, [])

    def test_fetched_reply_is_retained_after_concurrent_stop(self):
        CampaignLead.objects.filter(pk=self.enrollment.pk).update(status='REPLIED')
        with patch('campaigns.tasks.analyze_reply', return_value={'category': 'UNSUBSCRIBE'}):
            self.assertTrue(_process_gmail_reply(self.enrollment.pk, 'late', 'Unsubscribe', timezone.now()))
        self.enrollment.refresh_from_db()
        self.enrollment.lead.refresh_from_db()
        self.assertEqual(self.enrollment.status, 'REPLIED')
        self.assertTrue(self.enrollment.lead.global_unsubscribe)
        self.assertEqual(self.enrollment.processed_reply_ids, ['late'])

    def test_condition_step_queues_reply_before_timestamp(self):
        from campaigns.models import ConnectedEmailAccount, SequenceStep
        from campaigns.tasks import _execute_condition_reply_step, poll_gmail_for_replies
        from django.test import override_settings

        account = ConnectedEmailAccount.objects.create(
            organization=self.enrollment.organization, email_address='sender@example.test', provider='GOOGLE',
        )
        self.enrollment.campaign.connected_account = account
        self.enrollment.campaign.save(update_fields=['connected_account'])
        self.enrollment.last_sent_message_id = 'sent'
        self.enrollment.save(update_fields=['last_sent_message_id'])
        step = SequenceStep.objects.create(organization=self.enrollment.organization, campaign=self.enrollment.campaign, step_order=1, channel_type='CONDITION_REPLY')
        reply = {'sent': {'id': 'optout', 'text': 'Unsubscribe', 'internal_date': '1'}}
        with override_settings(ENABLE_AUTO_REPLY_DETECTION=True), patch(
            'campaigns.tasks.check_for_replies', return_value=reply,
        ), patch('campaigns.tasks.analyze_reply', return_value={'category': 'UNSUBSCRIBE'}):
            _execute_condition_reply_step(self.enrollment, step)
            self.enrollment.refresh_from_db()
            self.assertIsNotNone(self.enrollment.last_replied_at)
            self.assertEqual(self.enrollment.pending_reply_queue[0]['id'], 'optout')
            poll_gmail_for_replies()
        self.enrollment.lead.refresh_from_db()
        self.assertTrue(self.enrollment.lead.global_unsubscribe)

