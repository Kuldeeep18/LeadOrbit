import hashlib
import hmac
import json
import socket
from unittest.mock import Mock, patch

import requests
from celery.exceptions import Retry
from django.test import TestCase, override_settings
from rest_framework.test import APITestCase

from campaigns.models import Campaign, CampaignLead, SequenceStep
from campaigns.tasks import dispatch_outgoing_webhook
from tenants.net_security import is_safe_outgoing_webhook_url as _is_safe_outgoing_webhook_url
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

    @patch(
        "tenants.net_security.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    @patch("campaigns.tasks.post_pinned_webhook")
    def test_posts_json_payload_with_hmac_signature_and_timeout(self, post, _getaddrinfo):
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

    @patch("campaigns.tasks.post_pinned_webhook")
    def test_skips_when_webhook_is_not_configured(self, post):
        self.organization.webhook_url = ""
        self.organization.save(update_fields=["webhook_url"])

        result = dispatch_outgoing_webhook.apply(
            args=(str(self.organization.pk), "email.clicked", {})
        ).get()

        self.assertEqual(result["status"], "skipped")
        post.assert_not_called()

    @patch("campaigns.tasks.post_pinned_webhook")
    def test_rejects_localhost_destinations(self, post):
        self.organization.webhook_url = "http://127.0.0.1:8000/internal"
        self.organization.save(update_fields=["webhook_url"])

        result = dispatch_outgoing_webhook.apply(
            args=(str(self.organization.pk), "email.clicked", {})
        ).get()

        self.assertEqual(result["status"], "rejected")
        post.assert_not_called()

    @patch(
        "tenants.net_security.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    @patch(
        "campaigns.tasks.post_pinned_webhook",
        side_effect=requests.ConnectionError("connection refused"),
    )
    def test_connection_failure_requests_celery_retry(self, post, _getaddrinfo):
        with self.assertRaises(Retry):
            dispatch_outgoing_webhook.apply(
                args=(str(self.organization.pk), "lead.replied", {}),
                throw=False,
            )

        # Eager mode immediately executes one retry before surfacing Retry.
        self.assertEqual(post.call_count, 2)
        self.assertEqual(dispatch_outgoing_webhook.max_retries, 3)

    @patch(
        "tenants.net_security.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    def test_allows_public_ipv4_dns_resolution(self, _getaddrinfo):
        self.assertTrue(_is_safe_outgoing_webhook_url("https://hooks.example.com/leadorbit"))

    @patch(
        "tenants.net_security.socket.getaddrinfo",
        return_value=[(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", 443, 0, 0))],
    )
    def test_allows_public_ipv6_dns_resolution(self, _getaddrinfo):
        self.assertTrue(_is_safe_outgoing_webhook_url("https://hooks.example.com/leadorbit"))

    @patch(
        "tenants.net_security.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))],
    )
    def test_rejects_dns_resolving_to_private_ipv4(self, _getaddrinfo):
        self.assertFalse(_is_safe_outgoing_webhook_url("https://hooks.example.com/leadorbit"))

    @patch(
        "tenants.net_security.socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))],
    )
    def test_rejects_dns_resolving_to_link_local(self, _getaddrinfo):
        self.assertFalse(_is_safe_outgoing_webhook_url("http://hooks.example.com/latest/meta-data"))

    @patch(
        "tenants.net_security.socket.getaddrinfo",
        return_value=[(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", 443, 0, 0))],
    )
    def test_rejects_ipv4_mapped_ipv6_loopback(self, _getaddrinfo):
        self.assertFalse(_is_safe_outgoing_webhook_url("https://hooks.example.com/leadorbit"))

    @patch(
        "tenants.net_security.socket.getaddrinfo",
        return_value=[(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1%eth0", 443, 0, 1))],
    )
    def test_rejects_ipv6_with_scope_id(self, _getaddrinfo):
        self.assertFalse(_is_safe_outgoing_webhook_url("https://hooks.example.com/leadorbit"))

    @patch(
        "tenants.net_security.socket.getaddrinfo",
        return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ],
    )
    def test_rejects_mixed_public_and_private_dns_results(self, _getaddrinfo):
        self.assertFalse(_is_safe_outgoing_webhook_url("https://hooks.example.com/leadorbit"))

    @patch("tenants.net_security.socket.getaddrinfo", side_effect=socket.gaierror("Name or service not known"))
    def test_rejects_when_dns_lookup_fails(self, _getaddrinfo):
        self.assertFalse(_is_safe_outgoing_webhook_url("https://nonexistent.example.com/hook"))

    @patch("tenants.net_security.socket.getaddrinfo", return_value=[])
    def test_rejects_when_dns_returns_no_addresses(self, _getaddrinfo):
        self.assertFalse(_is_safe_outgoing_webhook_url("https://empty.example.com/hook"))

    @patch("tenants.net_security.socket.getaddrinfo", side_effect=socket.gaierror("Name or service not known"))
    @patch("campaigns.tasks.post_pinned_webhook")
    def test_dispatch_rejects_url_when_dns_fails_at_dispatch_time(self, post, _getaddrinfo):
        result = dispatch_outgoing_webhook.apply(
            args=(str(self.organization.pk), "email.opened", {})
        ).get()

        self.assertEqual(result, {"status": "rejected", "reason": "unsafe_webhook_url"})
        post.assert_not_called()

    def test_rejects_unsupported_schemes_credentials_and_invalid_ports(self):
        self.assertFalse(_is_safe_outgoing_webhook_url("ftp://hooks.example.com/leadorbit"))
        self.assertFalse(_is_safe_outgoing_webhook_url("https://user:pass@hooks.example.com/leadorbit"))
        self.assertFalse(_is_safe_outgoing_webhook_url("https://hooks.example.com:99999/leadorbit"))



class PinnedWebhookTransportTests(TestCase):
    @patch('tenants.net_security.requests.Session')
    @patch('tenants.net_security.socket.getaddrinfo', side_effect=[
        [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))],
    ])
    def test_rebinding_uses_validated_numeric_destination(self, dns, session_factory):
        from tenants.net_security import resolve_webhook_target, post_pinned_webhook
        url = 'https://hooks.example.com/hook'
        target = resolve_webhook_target(url)
        post_pinned_webhook(url, target, data=b'{}', headers={}, timeout=10)
        session = session_factory.return_value.__enter__.return_value
        session.post.assert_called_once_with('https://93.184.216.34:443/hook', data=b'{}', headers={'Host':'hooks.example.com'}, timeout=10, allow_redirects=False, verify=True)
        self.assertFalse(session.trust_env)
        adapter = session.mount.call_args.args[1]
        self.assertEqual(adapter.poolmanager.connection_pool_kw['server_hostname'], 'hooks.example.com')
        self.assertEqual(adapter.poolmanager.connection_pool_kw['assert_hostname'], 'hooks.example.com')
        dns.assert_called_once()

    @patch('tenants.net_security.socket.socket')
    @patch('tenants.net_security.socket.getaddrinfo', side_effect=[
        [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))],
    ])
    def test_connection_does_not_resolve_again(self, dns, socket_factory):
        from tenants.net_security import resolve_webhook_target, PinnedHTTPSConnection
        target = resolve_webhook_target('https://hooks.example.com/hook')
        connection = PinnedHTTPSConnection(target.ip, port=target.port, timeout=10,
                                           server_hostname=target.hostname)
        self.assertIs(connection._new_conn(), socket_factory.return_value)
        socket_factory.return_value.connect.assert_called_once_with(('93.184.216.34', 443))
        dns.assert_called_once()
