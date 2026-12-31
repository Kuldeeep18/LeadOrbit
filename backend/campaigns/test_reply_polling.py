from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from campaigns.gmail_service import check_for_replies
from campaigns.models import Campaign, CampaignLead, ConnectedEmailAccount
from campaigns.tasks import poll_gmail_for_replies
from leads.models import Lead
from tenants.models import Organization


@override_settings(ENABLE_AUTO_REPLY_DETECTION=True, FINISHED_REPLY_LOOKBACK_DAYS=14)
class GmailReplyPollingOptimizationTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Reply Polling Org")
        self.account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            email_address="sender@example.test",
            provider="GOOGLE",
            access_token="access-token",
            refresh_token="refresh-token",
        )
        self.campaign = Campaign.objects.create(
            organization=self.organization,
            name="Reply Test Campaign",
            status="ACTIVE",
            connected_account=self.account,
        )

    def _make_enrollment(
        self,
        email,
        *,
        status="ACTIVE",
        msg_id="msg-1",
        thread_id="",
        next_execution_time=None,
        ooo_resume_at=None,
    ):
        lead = Lead.objects.create(
            organization=self.organization,
            email=email,
            first_name="Test",
            last_name="Lead",
        )
        return CampaignLead.objects.create(
            organization=self.organization,
            campaign=self.campaign,
            lead=lead,
            status=status,
            last_sent_message_id=msg_id,
            sent_message_ids=[msg_id] if msg_id else [],
            gmail_thread_id=thread_id,
            next_execution_time=next_execution_time,
            ooo_resume_at=ooo_resume_at,
        )

    @patch("campaigns.gmail_service._build_service")
    def test_persisted_thread_ids_skip_messages_get_and_deduplicate_threads(
        self, build_service_mock
    ):
        service = MagicMock()
        build_service_mock.return_value = service
        service.users.return_value.threads.return_value.get.return_value.execute.return_value = {
            "messages": [
                {
                    "id": "reply-1",
                    "snippet": "Thanks for reaching out!",
                    "internalDate": "1730000000000",
                    "labelIds": ["INBOX"],
                    "payload": {"headers": [{"name": "From", "value": "lead@example.test"}]},
                }
            ]
        }

        replies = check_for_replies(
            self.account,
            ["msg-a", "msg-b"],
            include_identity=True,
            message_thread_ids={"msg-a": "thread-shared", "msg-b": "thread-shared"},
        )

        service.users.return_value.messages.return_value.get.assert_not_called()
        service.users.return_value.threads.return_value.get.assert_called_once()
        self.assertIn("msg-a", replies)
        self.assertIn("msg-b", replies)
        self.assertEqual(replies["msg-a"]["id"], "reply-1")

    @patch("campaigns.gmail_service._build_service")
    def test_empty_thread_id_falls_back_to_messages_get(self, build_service_mock):
        service = MagicMock()
        build_service_mock.return_value = service
        service.users.return_value.messages.return_value.get.return_value.execute.return_value = {
            "threadId": "thread-fallback"
        }
        service.users.return_value.threads.return_value.get.return_value.execute.return_value = {
            "messages": [
                {
                    "id": "reply-2",
                    "snippet": "Interested!",
                    "internalDate": "1730000000000",
                    "labelIds": ["INBOX"],
                    "payload": {"headers": [{"name": "From", "value": "lead@example.test"}]},
                }
            ]
        }

        replies = check_for_replies(
            self.account,
            ["msg-fallback"],
            include_identity=True,
            message_thread_ids={},
        )

        service.users.return_value.messages.return_value.get.assert_called_once()
        service.users.return_value.threads.return_value.get.assert_called_once()
        self.assertEqual(replies["msg-fallback"]["id"], "reply-2")

    @patch("campaigns.tasks.check_for_replies", return_value={})
    def test_poll_filters_stale_finished_and_includes_only_ooo_paused(
        self, check_replies_mock
    ):
        now = timezone.now()
        self._make_enrollment("active@example.test", status="ACTIVE", msg_id="msg-active", thread_id="t-active")
        self._make_enrollment("enrolled@example.test", status="ENROLLED", msg_id="msg-enrolled", thread_id="t-enrolled")
        self._make_enrollment(
            "recent-fin@example.test",
            status="FINISHED",
            msg_id="msg-recent-fin",
            thread_id="t-recent-fin",
            next_execution_time=now - timedelta(days=3),
        )
        self._make_enrollment(
            "stale-fin@example.test",
            status="FINISHED",
            msg_id="msg-stale-fin",
            thread_id="t-stale-fin",
            next_execution_time=now - timedelta(days=30),
        )
        self._make_enrollment(
            "ooo-paused@example.test",
            status="PAUSED",
            msg_id="msg-ooo",
            thread_id="t-ooo",
            ooo_resume_at=now + timedelta(days=2),
        )
        self._make_enrollment(
            "manual-paused@example.test",
            status="PAUSED",
            msg_id="msg-manual",
            thread_id="t-manual",
            ooo_resume_at=None,
        )

        poll_gmail_for_replies()

        check_replies_mock.assert_called_once()
        polled_msg_ids = set(check_replies_mock.call_args.args[1])
        passed_thread_map = check_replies_mock.call_args.kwargs["message_thread_ids"]

        self.assertEqual(
            polled_msg_ids,
            {"msg-active", "msg-enrolled", "msg-recent-fin", "msg-ooo"},
        )
        self.assertEqual(
            passed_thread_map,
            {
                "msg-active": "t-active",
                "msg-enrolled": "t-enrolled",
                "msg-recent-fin": "t-recent-fin",
                "msg-ooo": "t-ooo",
            },
        )
