from unittest.mock import Mock, patch

import dns.exception
import dns.resolver
from django.core.exceptions import DisallowedHost
from django.db import IntegrityError, transaction
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from tenants.custom_domain import (
    CustomDomainValidationError,
    normalize_tracking_domain,
    verify_cname_record,
)
from tenants.middleware import CustomDomainMiddleware
from tenants.models import Organization


class CustomDomainValidationTests(TestCase):
    def test_normalizes_valid_hostname(self):
        self.assertEqual(normalize_tracking_domain('  Track.Company.COM. '), 'track.company.com')

    def test_rejects_schemes_paths_ports_credentials_ips_and_local_hosts(self):
        invalid_inputs = [
            '',
            '   ',
            'https://track.company.com',
            'track.company.com/path',
            'track.company.com:8443',
            'user:pass@track.company.com',
            '127.0.0.1',
            '192.168.1.10',
            'localhost',
            'track.localhost',
            'track.local',
            'track.internal',
            'singlelabel',
            '-bad.company.com',
        ]
        for raw in invalid_inputs:
            with self.subTest(raw=raw):
                with self.assertRaises(CustomDomainValidationError):
                    normalize_tracking_domain(raw)

    @override_settings(TRACKING_CNAME_TARGET='track.leadorbit.example.com')
    @patch('tenants.custom_domain.dns.resolver.Resolver')
    def test_verify_cname_succeeds_for_matching_target(self, resolver_cls):
        record = Mock(target='track.leadorbit.example.com.')
        resolver_cls.return_value.resolve.return_value = [record]

        target = verify_cname_record('Track.Company.COM.')
        self.assertEqual(target, 'track.leadorbit.example.com')

    @override_settings(TRACKING_CNAME_TARGET='track.leadorbit.example.com')
    @patch('tenants.custom_domain.dns.resolver.Resolver')
    def test_verify_cname_rejects_wrong_target(self, resolver_cls):
        resolver_cls.return_value.resolve.return_value = [Mock(target='wrong.example.com.')]
        with self.assertRaises(CustomDomainValidationError):
            verify_cname_record('track.company.com')

    @override_settings(TRACKING_CNAME_TARGET='track.leadorbit.example.com')
    @patch('tenants.custom_domain.dns.resolver.Resolver')
    def test_verify_cname_rejects_multiple_cnames(self, resolver_cls):
        resolver_cls.return_value.resolve.return_value = [
            Mock(target='track.leadorbit.example.com.'),
            Mock(target='other.leadorbit.example.com.'),
        ]
        with self.assertRaises(CustomDomainValidationError):
            verify_cname_record('track.company.com')

    @override_settings(TRACKING_CNAME_TARGET='track.leadorbit.example.com')
    @patch('tenants.custom_domain.dns.resolver.Resolver')
    def test_verify_cname_fails_closed_on_dns_errors(self, resolver_cls):
        for exc in (
            dns.resolver.NXDOMAIN(),
            dns.resolver.NoAnswer(),
            dns.resolver.NoNameservers(),
            dns.exception.Timeout(),
        ):
            with self.subTest(exc=type(exc).__name__):
                resolver_cls.return_value.resolve.side_effect = exc
                with self.assertRaises(CustomDomainValidationError):
                    verify_cname_record('track.company.com')

    @override_settings(TRACKING_CNAME_TARGET='')
    def test_verify_cname_fails_when_server_target_unconfigured(self):
        with self.assertRaises(CustomDomainValidationError):
            verify_cname_record('track.company.com')


class OrganizationCustomDomainModelTests(TestCase):
    def test_domain_uniqueness_and_verification_reset_on_change(self):
        org1 = Organization.objects.create(
            name='Org 1',
            custom_tracking_domain='Track.One.Example.com.',
            custom_tracking_domain_verified=True,
            custom_tracking_domain_verified_at=timezone.now(),
        )
        self.assertEqual(org1.custom_tracking_domain, 'track.one.example.com')

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Organization.objects.create(name='Org 2', custom_tracking_domain='track.one.example.com')

        org1.custom_tracking_domain = 'track.two.example.com'
        org1.save(update_fields=['custom_tracking_domain'])
        org1.refresh_from_db()
        self.assertFalse(org1.custom_tracking_domain_verified)
        self.assertIsNone(org1.custom_tracking_domain_verified_at)


class CustomDomainMiddlewareTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.middleware = CustomDomainMiddleware(lambda r: r)
        self.verified_org = Organization.objects.create(
            name='Verified Org',
            custom_tracking_domain='track.verified.example.com',
            custom_tracking_domain_verified=True,
            custom_tracking_domain_verified_at=timezone.now(),
        )
        self.unverified_org = Organization.objects.create(
            name='Unverified Org',
            custom_tracking_domain='track.unverified.example.com',
            custom_tracking_domain_verified=False,
        )

    def test_verified_domain_attaches_org_and_rewrites_click_alias(self):
        request = self.factory.get(
            '/track/click/?t=abc&dest=https://example.com',
            HTTP_HOST='track.verified.example.com:443',
        )
        self.middleware.process_request(request)
        self.assertEqual(request.custom_domain_org, self.verified_org)
        self.assertEqual(request.path_info, '/api/v1/clicks/track/')
        self.assertEqual(request.GET['t'], 'abc')
        self.assertEqual(request.GET['dest'], 'https://example.com')

    def test_unverified_or_unrelated_host_does_not_attach_org_or_rewrite(self):
        for host in ('track.unverified.example.com', 'evil.example.com'):
            request = self.factory.get('/track/click/?t=abc', HTTP_HOST=host)
            response = self.middleware.process_request(request)
            self.assertIsNone(response)
            self.assertIsNone(request.custom_domain_org)
            self.assertEqual(request.path_info, '/track/click/')

    def test_verified_domain_permits_tracking_endpoints_and_aliases(self):
        cases = [
            ('/api/v1/clicks/track/', '/api/v1/clicks/track/'),
            ('/api/v1/opens/track/', '/api/v1/opens/track/'),
            ('/track/click', '/api/v1/clicks/track/'),
            ('/c/', '/api/v1/clicks/track/'),
            ('/track/open', '/api/v1/opens/track/'),
            ('/o/', '/api/v1/opens/track/'),
            ('/api/v1/clicks/track', '/api/v1/clicks/track/'),
            ('/api/v1/opens/track', '/api/v1/opens/track/'),
        ]
        for path, expected_path in cases:
            with self.subTest(path=path):
                request = self.factory.get(path, HTTP_HOST='track.verified.example.com')
                response = self.middleware.process_request(request)
                self.assertIsNone(response)
                self.assertEqual(request.custom_domain_org, self.verified_org)
                self.assertEqual(request.path_info, expected_path)

    def test_verified_domain_returns_404_for_non_tracking_paths(self):
        blocked_paths = [
            '/',
            '/admin/',
            '/api/v1/token/',
            '/api/v1/auth/register/',
            '/api/v1/webhooks/email/',
            '/api/v1/unsubscribe/123/token/',
            '/api/v1/campaigns/',
        ]
        for path in blocked_paths:
            with self.subTest(path=path):
                request = self.factory.get(path, HTTP_HOST='track.verified.example.com')
                response = self.middleware.process_request(request)
                self.assertIsNotNone(response)
                self.assertEqual(response.status_code, 404)

    def test_primary_host_is_unaffected_for_non_tracking_paths(self):
        for path in ('/admin/', '/api/v1/token/', '/api/v1/campaigns/'):
            with self.subTest(path=path):
                request = self.factory.get(path, HTTP_HOST='api.leadorbit.example.com')
                response = self.middleware.process_request(request)
                self.assertIsNone(response)
                self.assertIsNone(request.custom_domain_org)

    @override_settings(ALLOWED_HOSTS=['api.leadorbit.com'])
    def test_verified_domain_is_accepted_under_strict_allowed_hosts(self):
        request = self.factory.get('/c/', HTTP_HOST='Track.Verified.Example.com:443')
        self.assertIsNone(self.middleware.process_request(request))
        self.assertEqual(request.custom_domain_org, self.verified_org)
        self.assertEqual(request.path_info, '/api/v1/clicks/track/')
        self.assertEqual(request.get_host(), 'Track.Verified.Example.com:443')

    @override_settings(ALLOWED_HOSTS=['api.leadorbit.com'])
    def test_verified_domain_blocks_non_tracking_paths_under_strict_allowed_hosts(self):
        request = self.factory.get('/admin/', HTTP_HOST='track.verified.example.com')
        self.assertEqual(self.middleware.process_request(request).status_code, 404)
        with self.assertRaises(DisallowedHost):
            request.get_host()

    @override_settings(ALLOWED_HOSTS=['api.leadorbit.com'])
    def test_other_hosts_are_still_disallowed_under_strict_allowed_hosts(self):
        for host in (
            'track.unverified.example.com',
            'evil.example.com',
            'sub.track.verified.example.com',
            'track.verified.example.com:evil',
            'track.verified.example.com@evil.example.com',
        ):
            with self.subTest(host=host):
                request = self.factory.get('/c/', HTTP_HOST=host)
                self.assertIsNone(self.middleware.process_request(request))
                self.assertIsNone(request.custom_domain_org)
                self.assertEqual(request.path_info, '/c/')
                with self.assertRaises(DisallowedHost):
                    request.get_host()

    @override_settings(ALLOWED_HOSTS=['api.leadorbit.com'])
    def test_static_files_need_no_database_query_on_allowed_hosts(self):
        request = self.factory.get('/static/admin/css/base.css', HTTP_HOST='api.leadorbit.com')
        with self.assertNumQueries(0):
            self.assertIsNone(self.middleware.process_request(request))

    @override_settings(ALLOWED_HOSTS=['api.leadorbit.com'])
    def test_static_files_are_blocked_on_verified_domain(self):
        request = self.factory.get('/static/admin/css/base.css', HTTP_HOST='track.verified.example.com')
        self.assertEqual(self.middleware.process_request(request).status_code, 404)
