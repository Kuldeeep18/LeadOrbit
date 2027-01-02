from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core import signing
from django.test import TestCase, override_settings
from django.utils import timezone

from campaigns.google_auth_views import _serialize_connected_account
from campaigns.models import Campaign, ConnectedEmailAccount
from campaigns.oauth_health import _get_reconnect_recipients, _send_reconnect_warning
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

    @patch("campaigns.oauth_health.transaction.atomic")
    @patch("campaigns.oauth_health.send_mail", return_value=1)
    @patch("campaigns.oauth_health._build_service")
    def test_external_api_and_smtp_run_outside_atomic_transactions(
        self, build_service_mock, send_mail_mock, atomic_mock
    ):
        depth = {"value": 0}
        events = []

        @contextmanager
        def tracking_atomic(*args, **kwargs):
            depth["value"] += 1
            try:
                yield
            finally:
                depth["value"] -= 1

        atomic_mock.side_effect = tracking_atomic

        def build_service(account):
            events.append(("google", depth["value"]))
            raise RuntimeError("invalid_grant")

        def send_mail(*args, **kwargs):
            events.append(("smtp", depth["value"]))
            return 1

        build_service_mock.side_effect = build_service
        send_mail_mock.side_effect = send_mail

        result = verify_oauth_tokens_health()

        self.account.refresh_from_db()
        self.assertEqual(result, {"checked": 1, "disconnected": 1, "notified": 1})
        self.assertEqual(events, [("google", 0), ("smtp", 0)])
        self.assertEqual(self.account.oauth_health_status, "DISCONNECTED")

    @patch("campaigns.oauth_health.send_mail", return_value=1)
    @patch("campaigns.oauth_health._build_service")
    def test_concurrent_reconnect_is_not_overwritten(
        self, build_service_mock, send_mail_mock
    ):
        def simulate_reconnect(account):
            ConnectedEmailAccount._default_manager.filter(pk=account.pk).update(
                access_token="new-access-token",
                refresh_token="new-refresh-token",
                oauth_health_status="HEALTHY",
                oauth_health_notified_at=None,
            )
            raise RuntimeError("invalid_grant")

        build_service_mock.side_effect = simulate_reconnect

        result = verify_oauth_tokens_health()

        self.account.refresh_from_db()
        self.assertEqual(result, {"checked": 1, "disconnected": 1, "notified": 0})
        self.assertEqual(self.account.oauth_health_status, "HEALTHY")
        self.assertIsNone(self.account.oauth_health_notified_at)
        self.assertEqual(self.account.refresh_token, "new-refresh-token")

    @patch("campaigns.oauth_health.send_mail", return_value=1)
    @patch("campaigns.oauth_health._build_service")
    def test_stale_healthy_update_does_not_overwrite_newer_status(
        self, build_service_mock, send_mail_mock
    ):
        self.account.oauth_health_status = "DISCONNECTED"
        self.account.oauth_health_notified_at = timezone.now()
        self.account.save(update_fields=["oauth_health_status", "oauth_health_notified_at"])

        profile_request = MagicMock()

        def simulate_concurrent_change(account):
            ConnectedEmailAccount._default_manager.filter(pk=account.pk).update(
                refresh_token="rotated-refresh-token",
            )
            service = MagicMock()
            service.users.return_value.getProfile.return_value = profile_request
            return service

        build_service_mock.side_effect = simulate_concurrent_change

        result = verify_oauth_tokens_health()

        self.account.refresh_from_db()
        self.assertEqual(result, {"checked": 1, "disconnected": 0, "notified": 0})
        self.assertEqual(self.account.oauth_health_status, "DISCONNECTED")
        self.assertEqual(self.account.refresh_token, "rotated-refresh-token")

    @patch("campaigns.oauth_health._build_service", side_effect=RuntimeError("invalid_grant"))
    @patch("campaigns.oauth_health.send_mail", return_value=1)
    def test_inactive_connected_user_falls_back_to_active_verified_admin(
        self, send_mail_mock, build_service_mock
    ):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        admin = User.objects.create_user(
            email="admin@example.test",
            password="StrongPass123!",
            organization=self.organization,
            role=User.ROLE_ADMIN,
            is_active=True,
            is_email_verified=True,
        )

        result = verify_oauth_tokens_health()

        self.assertEqual(result["notified"], 1)
        self.assertEqual(send_mail_mock.call_args.args[3], [admin.email])

    @patch("campaigns.oauth_health._build_service", side_effect=RuntimeError("invalid_grant"))
    @patch("campaigns.oauth_health.send_mail", return_value=1)
    def test_unverified_connected_user_falls_back_to_admin(
        self, send_mail_mock, build_service_mock
    ):
        self.user.is_email_verified = False
        self.user.save(update_fields=["is_email_verified"])
        admin = User.objects.create_user(
            email="admin2@example.test",
            password="StrongPass123!",
            organization=self.organization,
            role=User.ROLE_ADMIN,
            is_active=True,
            is_email_verified=True,
        )

        result = verify_oauth_tokens_health()

        self.assertEqual(result["notified"], 1)
        self.assertEqual(send_mail_mock.call_args.args[3], [admin.email])

    @patch("campaigns.oauth_health._build_service", side_effect=RuntimeError("invalid_grant"))
    @patch("campaigns.oauth_health.send_mail", return_value=1)
    def test_missing_connected_user_falls_back_to_admin(
        self, send_mail_mock, build_service_mock
    ):
        self.account.connected_by = None
        self.account.save(update_fields=["connected_by"])
        admin = User.objects.create_user(
            email="admin3@example.test",
            password="StrongPass123!",
            organization=self.organization,
            role=User.ROLE_ADMIN,
            is_active=True,
            is_email_verified=True,
        )

        result = verify_oauth_tokens_health()

        self.assertEqual(result["notified"], 1)
        self.assertCountEqual(
            send_mail_mock.call_args.args[3], [self.user.email, admin.email]
        )

    @patch("campaigns.oauth_health._build_service", side_effect=RuntimeError("invalid_grant"))
    @patch("campaigns.oauth_health.send_mail", return_value=1)
    def test_no_email_sent_when_no_eligible_admin_exists(
        self, send_mail_mock, build_service_mock
    ):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        User.objects.create_user(
            email="unverified-admin@example.test",
            password="StrongPass123!",
            organization=self.organization,
            role=User.ROLE_ADMIN,
            is_active=True,
            is_email_verified=False,
        )
        User.objects.create_user(
            email="inactive-admin@example.test",
            password="StrongPass123!",
            organization=self.organization,
            role=User.ROLE_ADMIN,
            is_active=False,
            is_email_verified=True,
        )

        result = verify_oauth_tokens_health()

        self.assertEqual(result, {"checked": 1, "disconnected": 1, "notified": 0})
        send_mail_mock.assert_not_called()

    @patch("campaigns.oauth_health.send_mail", return_value=1)
    def test_missing_organization_is_handled_safely(self, send_mail_mock):
        account = SimpleNamespace(
            pk="test-id",
            email_address="orphan@example.test",
            connected_by=None,
            organization_id=None,
        )

        self.assertEqual(_get_reconnect_recipients(account), [])
        self.assertFalse(_send_reconnect_warning(account))
        send_mail_mock.assert_not_called()

    @patch("campaigns.oauth_health._build_service", side_effect=RuntimeError("invalid_grant"))
    @patch("campaigns.oauth_health.send_mail", return_value=1)
    def test_expired_pending_claim_is_retried_and_completed_warning_is_not_resent(
        self, send_mail_mock, build_service_mock
    ):
        from datetime import timedelta

        # Simulate an interrupted worker that left an expired pending claim.
        self.account.oauth_health_status = "DISCONNECTED_PENDING"
        self.account.oauth_health_notified_at = timezone.now() - timedelta(minutes=10)
        self.account.save(update_fields=["oauth_health_status", "oauth_health_notified_at"])

        first = verify_oauth_tokens_health()
        second = verify_oauth_tokens_health()

        self.account.refresh_from_db()
        self.assertEqual(first, {"checked": 1, "disconnected": 1, "notified": 1})
        self.assertEqual(second, {"checked": 1, "disconnected": 1, "notified": 0})
        self.assertEqual(send_mail_mock.call_count, 1)
        self.assertEqual(self.account.oauth_health_status, "DISCONNECTED")


@override_settings(FRONTEND_BASE_URL="https://app.example.test")
class GoogleReconnectHealthResetTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Reconnect Health Test")
        self.user = User.objects.create_user(
            email="reconnect-owner@example.test",
            password="StrongPass123!",
            organization=self.organization,
            role="ADMIN",
        )

    def _run_google_callback(self, google_email):
        state = signing.dumps(
            {
                "user_id": str(self.user.id),
                "org_id": str(self.organization.id),
                "frontend_origin": "https://app.example.test",
            },
            salt="leadorbit-google-oauth-state",
        )
        with patch("campaigns.google_auth_views.requests.post") as mock_post, patch(
            "campaigns.google_auth_views.requests.get"
        ) as mock_get:
            mock_post.return_value.status_code = 200
            mock_post.return_value.json.return_value = {
                "access_token": "new-access-token",
                "refresh_token": "new-refresh-token",
                "expires_in": 3600,
            }
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {"email": google_email}
            return self.client.get(
                "/api/v1/auth/google/callback",
                {"code": "authorization-code", "state": state},
            )

    def test_google_reconnect_resets_oauth_health_status(self):
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address="sender@example.test",
            provider="GOOGLE",
            access_token="old-access-token",
            refresh_token="old-refresh-token",
            oauth_health_status="DISCONNECTED",
            oauth_health_notified_at=timezone.now(),
        )

        response = self._run_google_callback("sender@example.test")

        self.assertEqual(response.status_code, 302)
        self.assertIn("google_auth=updated", response["Location"])
        account.refresh_from_db()
        self.assertEqual(account.oauth_health_status, "HEALTHY")
        self.assertIsNone(account.oauth_health_notified_at)
        self.assertEqual(account.access_token, "new-access-token")
        self.assertEqual(account.refresh_token, "new-refresh-token")

    def test_google_reconnect_clears_pending_disconnection_warning(self):
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            connected_by=self.user,
            email_address="pending@example.test",
            provider="GOOGLE",
            access_token="old-access-token",
            refresh_token="old-refresh-token",
            oauth_health_status="DISCONNECTED_PENDING",
            oauth_health_notified_at=timezone.now(),
        )

        response = self._run_google_callback("pending@example.test")

        self.assertEqual(response.status_code, 302)
        account.refresh_from_db()
        self.assertEqual(account.oauth_health_status, "HEALTHY")
        self.assertIsNone(account.oauth_health_notified_at)

    def test_new_google_connection_starts_healthy(self):
        response = self._run_google_callback("fresh@example.test")

        self.assertEqual(response.status_code, 302)
        self.assertIn("google_auth=connected", response["Location"])
        account = ConnectedEmailAccount.objects.get(
            organization=self.organization,
            connected_by=self.user,
            provider="GOOGLE",
            email_address="fresh@example.test",
        )
        self.assertEqual(account.oauth_health_status, "HEALTHY")
        self.assertIsNone(account.oauth_health_notified_at)

    def test_serialize_connected_account_exposes_oauth_health_status(self):
        for health_status in ("HEALTHY", "DISCONNECTED", "DISCONNECTED_PENDING", "UNKNOWN"):
            with self.subTest(oauth_health_status=health_status):
                account = ConnectedEmailAccount(
                    email_address="sender@example.test",
                    provider="GOOGLE",
                    oauth_health_status=health_status,
                )

                data = _serialize_connected_account(account)

                self.assertEqual(data["oauth_health_status"], health_status)
