import hashlib
import hmac
import json
from unittest.mock import Mock, patch

import requests
from django.test import TestCase, override_settings
from rest_framework.test import APITestCase

from campaigns.models import Campaign, CampaignLead, SequenceStep
from campaigns.tasks import dispatch_outgoing_webhook
from leads.models import Lead
from tenants.models import Organization
from users.models import User


class OutgoingWebhookDispatcherTests(TestCase):
    def setUp(self):
        self.organization = Organization.objects.create(
            name="Webhook organization",
            webhook_url="https://hooks.example.com/leadorbit",
            webhook_secret="test-webhook-secret",
        )

    @patch("campaigns.tasks.requests.post")
    def test_posts_json_payload_with_hmac_signature_and_timeout(self, post):
        post.return_value = Mock(status_code=202)

        result = dispatch_outgoing_webhook.apply(
            args=(
                str(self.organization.pk),
                "email.opened",
                {"lead": {"id": "lead-123", "email": "lead@example.com"}},
            )
        ).get()

        self.assertEqual(result, {"status": "sent", "status_code": 202})
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], self.organization.webhook_url)
        self.assertEqual(kwargs["timeout"], 10)
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["headers"]["Content-Type"], "application/json")

        body = kwargs["data"]
        decoded = json.loads(body)
        self.assertEqual(decoded["event_type"], "email.opened")
        self.assertIn("timestamp", decoded)
        self.assertEqual(decoded["data"]["lead"]["email"], "lead@example.com")

        expected_signature = hmac.new(
            self.organization.webhook_secret.encode("utf-8"),
            body,
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(
            kwargs["headers"]["X-LeadOrbit-Signature"],
            f"sha256={expected_signature}",
        )

    @patch("campaigns.tasks.requests.post")
    def test_skips_when_webhook_is_not_configured(self, post):
        self.organization.webhook_url = ""
        self.organization.save(update_fields=["webhook_url"])

        result = dispatch_outgoing_webhook.apply(
            args=(str(self.organization.pk), "email.clicked", {})
        ).get()

        self.assertEqual(result["status"], "skipped")
        post.assert_not_called()

    @patch("campaigns.tasks.requests.post")
    def test_rejects_localhost_destinations(self, post):
        self.organization.webhook_url = "http://127.0.0.1:8000/internal"
        self.organization.save(update_fields=["webhook_url"])

        result = dispatch_outgoing_webhook.apply(
            args=(str(self.organization.pk), "email.clicked", {})
        ).get()

        self.assertEqual(result["status"], "rejected")
        post.assert_not_called()

    @patch(
        "campaigns.tasks.requests.post",
        side_effect=requests.ConnectionError("connection refused"),
    )
    def test_retries_connection_failures_up_to_three_times(self, post):
        result = dispatch_outgoing_webhook.apply(
            args=(str(self.organization.pk), "lead.replied", {}),
            throw=False,
        )

        self.assertTrue(result.failed())
        self.assertEqual(post.call_count, 4)



class OutgoingWebhookEventTests(APITestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name="Event organization")
        self.user = User.objects.create_user(
            email="owner@events.test",
            password="StrongPass123!",
            organization=self.organization,
            role="ADMIN",
        )
        self.client.force_authenticate(self.user)
        self.campaign = Campaign.objects.create(
            organization=self.organization,
            name="Event campaign",
            status="ACTIVE",
            settings={"track_opens": True, "track_clicks": True},
        )
        self.lead = Lead.objects.create(
            organization=self.organization,
            email="recipient@events.test",
            first_name="Event",
            last_name="Lead",
        )
        self.step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=self.campaign,
            step_order=1,
            channel_type="EMAIL",
        )
        self.campaign_lead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=self.campaign,
            lead=self.lead,
            current_step=self.step,
            status="ACTIVE",
        )

    @override_settings(WEBHOOK_SECRET="hook-secret")
    def test_open_click_and_reply_events_are_queued(self):
        with patch("campaigns.tasks.dispatch_outgoing_webhook.delay") as dispatch:
            with self.captureOnCommitCallbacks(execute=True):
                opened = self.client.post(
                    "/api/v1/webhooks/email/",
                    {"event": "open", "email": self.lead.email},
                    format="json",
                    HTTP_X_WEBHOOK_SECRET="hook-secret",
                )
                clicked = self.client.post(
                    "/api/v1/webhooks/email/",
                    {"event": "click", "email": self.lead.email},
                    format="json",
                    HTTP_X_WEBHOOK_SECRET="hook-secret",
                )
                replied = self.client.post(
                    "/api/v1/webhooks/email/",
                    {"event": "reply", "email": self.lead.email},
                    format="json",
                    HTTP_X_WEBHOOK_SECRET="hook-secret",
                )

        self.assertEqual(opened.status_code, 200)
        self.assertEqual(clicked.status_code, 200)
        self.assertEqual(replied.status_code, 200)
        self.assertEqual(
            [call.args[1] for call in dispatch.call_args_list],
            ["email.opened", "email.clicked", "lead.replied"],
        )
        self.assertEqual(dispatch.call_count, 3)

    @override_settings(WEBHOOK_SECRET="hook-secret")
    def test_duplicate_reply_does_not_emit_duplicate_webhook(self):
        with patch("campaigns.tasks.dispatch_outgoing_webhook.delay") as dispatch:
            with self.captureOnCommitCallbacks(execute=True):
                for _ in range(2):
                    response = self.client.post(
                        "/api/v1/webhooks/email/",
                        {"event": "reply", "email": self.lead.email},
                        format="json",
                        HTTP_X_WEBHOOK_SECRET="hook-secret",
                    )
                    self.assertEqual(response.status_code, 200)

        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.args[1], "lead.replied")
