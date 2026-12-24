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
