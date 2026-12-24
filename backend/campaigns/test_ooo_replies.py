from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from campaigns.ai import analyze_reply
from campaigns.models import Campaign, CampaignLead
from campaigns.tasks import _handle_detected_campaign_reply, resume_ooo_paused_lead
from leads.models import Lead
from tenants.models import Organization


class OutOfOfficeReplyTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="OOO Test Org")
        self.campaign = Campaign.objects.create(
            organization=self.organization,
            name="OOO sequence",
            status="ACTIVE",
        )
        self.lead = Lead.objects.create(
            organization=self.organization,
            email="away@example.test",
        )
        self.campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=self.campaign,
            lead=self.lead,
            status="ACTIVE",
        )

    @override_settings(AI_PROVIDER="ollama", OLLAMA_BASE_URL="http://localhost:11434")
    @patch("campaigns.ai._ollama_chat", return_value='{"category":"OUT_OF_OFFICE"}')
    def test_analyze_reply_returns_structured_ooo_category(self, mocked_chat):
        result = analyze_reply("I am out of office until Monday.", self.organization)
        self.assertEqual(result, {"category": "OUT_OF_OFFICE"})
        mocked_chat.assert_called_once()

    @patch("campaigns.tasks.analyze_reply", return_value={"category": "OUT_OF_OFFICE"})
    @patch("campaigns.tasks.resume_ooo_paused_lead.apply_async")
    def test_ooo_reply_pauses_lead_and_schedules_resume(self, schedule, _classifier):
        now = timezone.now()
        _handle_detected_campaign_reply(
            self.campaign_lead,
            now=now,
            reply_text="I am away until next week.",
        )

        self.campaign_lead.refresh_from_db()
        self.assertEqual(self.campaign_lead.status, "PAUSED")
        self.assertEqual(self.campaign_lead.ooo_resume_at, now + timedelta(days=7))
        self.assertEqual(self.campaign_lead.next_execution_time, now + timedelta(days=7))
        schedule.assert_called_once()
        self.assertEqual(schedule.call_args.kwargs["eta"], now + timedelta(days=7))

    def test_resume_task_activates_only_matching_ooo_pause(self):
        resume_at = timezone.now() + timedelta(days=7)
        self.campaign_lead.status = "PAUSED"
        self.campaign_lead.ooo_resume_at = resume_at
        self.campaign_lead.next_execution_time = resume_at
        self.campaign_lead.save(update_fields=["status", "ooo_resume_at", "next_execution_time"])

        result = resume_ooo_paused_lead.run(
            str(self.campaign_lead.pk),
            resume_at.isoformat(),
        )

        self.campaign_lead.refresh_from_db()
        self.assertEqual(result["status"], "resumed")
        self.assertEqual(self.campaign_lead.status, "ACTIVE")
        self.assertIsNone(self.campaign_lead.ooo_resume_at)
        self.assertLessEqual(self.campaign_lead.next_execution_time, timezone.now())

    def test_stale_resume_task_does_not_resume_a_different_pause(self):
        resume_at = timezone.now() + timedelta(days=7)
        self.campaign_lead.status = "PAUSED"
        self.campaign_lead.ooo_resume_at = resume_at
        self.campaign_lead.save(update_fields=["status", "ooo_resume_at"])

        result = resume_ooo_paused_lead.run(
            str(self.campaign_lead.pk),
            (resume_at - timedelta(days=1)).isoformat(),
        )

        self.campaign_lead.refresh_from_db()
        self.assertEqual(result["reason"], "stale_resume_task")
        self.assertEqual(self.campaign_lead.status, "PAUSED")

    @patch("campaigns.tasks.analyze_reply", return_value={"category": "INTERESTED"})
    @patch("campaigns.tasks.resume_ooo_paused_lead.apply_async")
    def test_non_ooo_reply_keeps_normal_reply_behavior(self, schedule, _classifier):
        _handle_detected_campaign_reply(
            self.campaign_lead,
            reply_text="Thanks, I would like to learn more.",
        )
        self.campaign_lead.refresh_from_db()
        self.assertEqual(self.campaign_lead.status, "REPLIED")
        self.assertIsNone(self.campaign_lead.ooo_resume_at)
        schedule.assert_not_called()


    @override_settings(ENABLE_AUTO_REPLY_DETECTION=True)
    @patch("campaigns.tasks.analyze_reply", return_value={"category": "OUT_OF_OFFICE"})
    @patch("campaigns.tasks.resume_ooo_paused_lead.apply_async")
    def test_resumed_ooo_reply_is_not_processed_again(self, schedule, classifier):
        from campaigns.models import ConnectedEmailAccount
        from campaigns.tasks import poll_gmail_for_replies

        account = ConnectedEmailAccount.objects.create(
            organization=self.organization, email_address="sender@example.test",
            provider="GOOGLE",
        )
        self.campaign.connected_account = account
        self.campaign.save(update_fields=["connected_account"])
        self.campaign_lead.last_sent_message_id = "original-message"
        self.campaign_lead.save(update_fields=["last_sent_message_id"])
        with patch("campaigns.tasks.check_for_replies", return_value={"original-message": {"id": "ooo-1", "text": "Away"}}) as check:
            self.assertEqual(poll_gmail_for_replies(), "Detected 1 new replies.")
            self.campaign_lead.refresh_from_db()
            original_reply = self.campaign_lead.last_replied_at
            resume_ooo_paused_lead.run(
                str(self.campaign_lead.pk), self.campaign_lead.ooo_resume_at.isoformat(),
            )
            self.assertEqual(poll_gmail_for_replies(), "Detected 0 new replies.")
        self.campaign_lead.refresh_from_db()
        self.assertEqual(self.campaign_lead.status, "ACTIVE")
        self.assertEqual(self.campaign_lead.last_replied_at, original_reply)
        self.assertIsNone(self.campaign_lead.ooo_resume_at)
        schedule.assert_called_once()
        classifier.assert_called_once()
        self.assertEqual(check.call_count, 2)

        classifier.return_value = {'category': 'UNSUBSCRIBE'}
        with patch('campaigns.tasks.check_for_replies', return_value={
            'original-message': {'id': 'reply-2', 'text': 'Unsubscribe me'},
        }):
            self.assertEqual(poll_gmail_for_replies(), 'Detected 1 new replies.')
        self.lead.refresh_from_db()
        self.assertTrue(self.lead.global_unsubscribe)
        self.campaign_lead.refresh_from_db()
        self.assertEqual(self.campaign_lead.processed_reply_ids, ['ooo-1', 'reply-2'])
        schedule.assert_called_once()

    @override_settings(ENABLE_AUTO_REPLY_DETECTION=True)
    def test_legacy_timestamp_skips_old_reply_but_accepts_new_message(self):
        from campaigns.models import ConnectedEmailAccount
        from campaigns.tasks import poll_gmail_for_replies

        account = ConnectedEmailAccount.objects.create(
            organization=self.organization, email_address="sender@example.test", provider="GOOGLE",
        )
        self.campaign.connected_account = account
        self.campaign.save(update_fields=["connected_account"])
        now = timezone.now()
        self.campaign_lead.last_sent_message_id = "sent"
        self.campaign_lead.last_replied_at = now
        self.campaign_lead.save(update_fields=["last_sent_message_id", "last_replied_at"])
        old = {"sent": {"id": "old", "text": "Away", "internal_date": str(int(now.timestamp() * 1000) - 1000)}}
        new = {"sent": {"id": "new", "text": "Unsubscribe", "internal_date": str(int(now.timestamp() * 1000) + 1000)}}
        with patch("campaigns.tasks.check_for_replies", return_value=old), patch("campaigns.tasks.analyze_reply") as classify:
            self.assertEqual(poll_gmail_for_replies(), "Detected 0 new replies.")
            classify.assert_not_called()
        with patch("campaigns.tasks.check_for_replies", return_value=new), patch(
            "campaigns.tasks.analyze_reply", return_value={"category": "UNSUBSCRIBE"}
        ):
            self.assertEqual(poll_gmail_for_replies(), "Detected 1 new replies.")
        self.lead.refresh_from_db()
        self.assertTrue(self.lead.global_unsubscribe)

    @override_settings(ENABLE_AUTO_REPLY_DETECTION=True)
    def test_poll_collects_new_reply_before_retrying_pending_reply(self):
        from campaigns.models import ConnectedEmailAccount
        from campaigns.tasks import poll_gmail_for_replies

        account = ConnectedEmailAccount.objects.create(
            organization=self.organization, email_address="sender@example.test", provider="GOOGLE",
        )
        self.campaign.connected_account = account
        self.campaign.save(update_fields=["connected_account"])
        self.campaign_lead.last_sent_message_id = "sent"
        self.campaign_lead.pending_reply_queue = [
            {"id": "old", "text": "Hello", "at": timezone.now().isoformat()},
        ]
        self.campaign_lead.save(update_fields=["last_sent_message_id", "pending_reply_queue"])
        with patch("campaigns.tasks.check_for_replies", return_value={
            "sent": {"id": "new", "text": "Unsubscribe"},
        }), patch("campaigns.tasks.analyze_reply", side_effect=[
            {"category": "OTHER"}, {"category": "UNSUBSCRIBE"},
        ]):
            poll_gmail_for_replies()
        self.campaign_lead.refresh_from_db()
        self.lead.refresh_from_db()
        self.assertEqual(self.campaign_lead.processed_reply_ids, ["old", "new"])
        self.assertEqual(self.campaign_lead.pending_reply_queue, [])
        self.assertTrue(self.lead.global_unsubscribe)
