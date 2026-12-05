import hashlib
import hmac
import json
from unittest.mock import Mock, patch

import requests
from celery.exceptions import Retry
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
    def test_connection_failure_requests_celery_retry(self, post):
        with self.assertRaises(Retry):
            dispatch_outgoing_webhook.apply(
                args=(str(self.organization.pk), "lead.replied", {}),
                throw=False,
            )

        # Eager mode immediately executes one retry before surfacing Retry.
        self.assertEqual(post.call_count, 2)
        self.assertEqual(dispatch_outgoing_webhook.max_retries, 3)

