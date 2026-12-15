from unittest.mock import MagicMock, patch

from django.test import TestCase, override_settings

from campaigns.models import Campaign, ConnectedEmailAccount
from campaigns.tasks import verify_oauth_tokens_health
from tenants.models import Organization
from users.models import User


@override_settings(FRONTEND_BASE_URL="https://app.example.test")
class OAuthTokenHealthTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="OAuth Health Test")
        self.user = User.objects.create_user(
            email="owner@example.test",
            password="StrongPass123!",
            organization=self.organization,
            role='ADMIN',
        )
        self.account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address="sender@example.test",
            provider="GOOGLE",
            access_token="access-token-placeholder",
            refresh_token="refresh-token-placeholder",
        )
        Campaign.objects.create(
            organization=self.organization,
            name="Active campaign",
            status="ACTIVE",
            connected_account=self.account,
        )

    @patch("campaigns.oauth_health._build_service")
    @patch("campaigns.oauth_health.send_mail", return_value=1)
    def test_disconnection_sends_one_warning_and_deduplicates_daily_alerts(
        self, send_mail_mock, build_service_mock
    ):
        build_service_mock.side_effect = RuntimeError("invalid_grant")

        first = verify_oauth_tokens_health()
        second = verify_oauth_tokens_health()

        self.account.refresh_from_db()
        self.assertEqual(first, {"checked": 1, "disconnected": 1, "notified": 1})
        self.assertEqual(second, {"checked": 1, "disconnected": 1, "notified": 0})
        self.assertEqual(send_mail_mock.call_count, 1)
        self.assertEqual(self.account.oauth_health_status, "DISCONNECTED")
        self.assertIsNotNone(self.account.oauth_health_notified_at)
        self.assertEqual(send_mail_mock.call_args.args[0], "Action Required: Reconnect your mailbox")
        self.assertEqual(send_mail_mock.call_args.args[3], [self.user.email])
        self.assertIn(
            "Reconnect it here: https://app.example.test/settings.html\n",
            send_mail_mock.call_args.args[1],
        )

    @override_settings(FRONTEND_BASE_URL="")
    @patch("campaigns.oauth_health._build_service", side_effect=RuntimeError("invalid_grant"))
    @patch("campaigns.oauth_health.send_mail", return_value=1)
    def test_warning_without_frontend_url_points_to_settings_text(
        self, send_mail_mock, build_service_mock
    ):
        verify_oauth_tokens_health()

        body = send_mail_mock.call_args.args[1]
        self.assertIn("Reconnect it here: your LeadOrbit mailbox settings", body)
        self.assertNotIn("/settings", body)

    @patch("campaigns.oauth_health._build_service")
    @patch("campaigns.oauth_health.send_mail", return_value=1)
    def test_successful_handshake_marks_account_healthy(
        self, send_mail_mock, build_service_mock
    ):
        profile_request = MagicMock()
        build_service_mock.return_value.users.return_value.getProfile.return_value = profile_request
        self.account.oauth_health_status = "DISCONNECTED"
        from django.utils import timezone
        self.account.oauth_health_notified_at = timezone.now()
        self.account.save(update_fields=["oauth_health_status", "oauth_health_notified_at"])

        result = verify_oauth_tokens_health()

        self.account.refresh_from_db()
        self.assertEqual(result, {"checked": 1, "disconnected": 0, "notified": 0})
        self.assertEqual(self.account.oauth_health_status, "HEALTHY")
        self.assertIsNone(self.account.oauth_health_notified_at)
        send_mail_mock.assert_not_called()

    @patch("campaigns.oauth_health._build_service", side_effect=RuntimeError("invalid_grant"))
    @patch("campaigns.oauth_health.send_mail", return_value=1)
    def test_missing_owner_email_does_not_mark_warning_as_sent(
        self, send_mail_mock, build_service_mock
    ):
        self.user.email = ""
        self.user.save(update_fields=["email"])

        result = verify_oauth_tokens_health()

        self.account.refresh_from_db()
        self.assertEqual(result, {"checked": 1, "disconnected": 1, "notified": 0})
        self.assertEqual(self.account.oauth_health_status, "UNKNOWN")
        send_mail_mock.assert_not_called()

    def test_inactive_campaign_accounts_are_not_checked(self):
        Campaign.objects.filter(connected_account=self.account).update(status="PAUSED")

        result = verify_oauth_tokens_health()

        self.assertEqual(result, {"checked": 0, "disconnected": 0, "notified": 0})
