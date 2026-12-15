import logging
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from rest_framework.test import APITestCase

from campaigns.views import CampaignViewSet
from leads.models import Lead
from tenants.middleware import TenantIsolationMiddleware
from tenants.models import Organization
from tenants.security import RateLimitMiddleware, get_client_ip
from tenants.throttles import TenantAIThrottle, TenantRateThrottle
from users.models import User


class ClientIpTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_uses_cloudflare_header_on_render(self):
        # Header shape Render (behind Cloudflare) actually sends.
        request = self.factory.get(
            '/api/v1/',
            HTTP_TRUE_CLIENT_IP='81.97.145.24',
            HTTP_X_FORWARDED_FOR='81.97.145.24, 172.71.195.88, 10.226.252.196',
            REMOTE_ADDR='10.226.252.196',
        )
        self.assertEqual(get_client_ip(request), '81.97.145.24')

    def test_ignores_spoofed_left_most_forwarded_for_entry(self):
        request = self.factory.get(
            '/api/v1/',
            HTTP_X_FORWARDED_FOR='1.2.3.4, 81.97.145.24, 172.18.0.5',
            REMOTE_ADDR='172.18.0.6',
        )
        self.assertEqual(get_client_ip(request), '81.97.145.24')

    def test_falls_back_to_remote_addr(self):
        request = self.factory.get('/api/v1/', REMOTE_ADDR='203.0.113.9')
        self.assertEqual(get_client_ip(request), '203.0.113.9')


class RateLimitMiddlewareTests(TestCase):
    def setUp(self):
        RateLimitMiddleware._requests.clear()

    def tearDown(self):
        RateLimitMiddleware._requests.clear()

    @override_settings(API_RATE_LIMIT_PER_MINUTE=2)
    def test_limits_each_client_separately(self):
        for _ in range(2):
            self.assertNotEqual(self.client.get('/api/v1/', HTTP_CF_CONNECTING_IP='81.97.145.24').status_code, 429)

        self.assertEqual(self.client.get('/api/v1/', HTTP_CF_CONNECTING_IP='81.97.145.24').status_code, 429)
        self.assertNotEqual(self.client.get('/api/v1/', HTTP_CF_CONNECTING_IP='81.97.145.25').status_code, 429)

    @override_settings(API_RATE_LIMIT_PER_MINUTE=0)
    def test_zero_disables_the_limit(self):
        for _ in range(5):
            self.assertNotEqual(self.client.get('/api/v1/').status_code, 429)


class RedisRateLimitMiddlewareTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        from tenants.security import RateLimitMiddleware
        cache.clear()
        RateLimitMiddleware._requests.clear()

    def test_per_endpoint_rate_limits(self):
        from django.test import RequestFactory, override_settings
        from tenants.security import RateLimitMiddleware

        rf = RequestFactory()
        mw = RateLimitMiddleware(lambda req: None)

        with override_settings(API_RATE_LIMIT_PER_MINUTE=5, AUTH_RATE_LIMIT_PER_MINUTE=2):
            # Auth endpoint hits stricter limit of 2
            self.assertIsNone(mw.process_request(rf.post('/api/v1/token/')))
            self.assertIsNone(mw.process_request(rf.post('/api/v1/token/')))
            blocked = mw.process_request(rf.post('/api/v1/token/'))
            self.assertIsNotNone(blocked)
            self.assertEqual(blocked.status_code, 429)

            # General API endpoint still has its own quota
            self.assertIsNone(mw.process_request(rf.get('/api/v1/leads/')))

    def test_graceful_fallback_when_cache_unavailable(self):
        from unittest.mock import patch
        from django.test import RequestFactory, override_settings
        from tenants.security import RateLimitMiddleware

        rf = RequestFactory()
        mw = RateLimitMiddleware(lambda req: None)

        with override_settings(API_RATE_LIMIT_PER_MINUTE=2):
            with patch('tenants.security.cache.add', side_effect=ConnectionError('Redis down')):
                self.assertIsNone(mw.process_request(rf.get('/api/v1/leads/')))
                self.assertIsNone(mw.process_request(rf.get('/api/v1/leads/')))
                blocked = mw.process_request(rf.get('/api/v1/leads/'))
                self.assertIsNotNone(blocked)
                self.assertEqual(blocked.status_code, 429)


class TenantThrottleKeyTests(SimpleTestCase):
    def _request_for(self, user):
        request = RequestFactory().get('/api/v1/leads/')
        request.user = user
        return request

    def test_same_tenant_uses_the_same_bucket(self):
        organization_id = uuid.uuid4()
        user = SimpleNamespace(is_authenticated=True, organization_id=organization_id)
        throttle = TenantRateThrottle()

        self.assertEqual(
            throttle.get_cache_key(self._request_for(user), None),
            throttle.get_cache_key(self._request_for(user), None),
        )

    def test_different_tenants_use_different_buckets(self):
        first_user = SimpleNamespace(is_authenticated=True, organization_id=uuid.uuid4())
        second_user = SimpleNamespace(is_authenticated=True, organization_id=uuid.uuid4())
        throttle = TenantRateThrottle()

        self.assertNotEqual(
            throttle.get_cache_key(self._request_for(first_user), None),
            throttle.get_cache_key(self._request_for(second_user), None),
        )

    def test_anonymous_requests_are_not_tenant_throttled(self):
        user = SimpleNamespace(is_authenticated=False, organization_id=uuid.uuid4())

        self.assertIsNone(TenantRateThrottle().get_cache_key(self._request_for(user), None))

    def test_users_without_an_organization_do_not_share_a_global_bucket(self):
        user = SimpleNamespace(is_authenticated=True, organization_id=None)

        self.assertIsNone(TenantRateThrottle().get_cache_key(self._request_for(user), None))

    def test_ai_scope_uses_a_separate_bucket(self):
        user = SimpleNamespace(is_authenticated=True, organization_id=uuid.uuid4())

        general_key = TenantRateThrottle().get_cache_key(self._request_for(user), None)
        ai_key = TenantAIThrottle().get_cache_key(self._request_for(user), None)

        self.assertNotEqual(general_key, ai_key)
        self.assertIn('tenant_ai', ai_key)


class TenantThrottleAPITests(APITestCase):
    def setUp(self):
        cache.clear()
        self.org_a = Organization.objects.create(name='Throttle Org A')
        self.org_b = Organization.objects.create(name='Throttle Org B')
        self.user_a = User.objects.create_user(
            email='throttle-a@example.com',
            password='StrongPass123!',
            organization=self.org_a,
            role=User.ROLE_ADMIN,
        )
        self.user_b = User.objects.create_user(
            email='throttle-b@example.com',
            password='StrongPass123!',
            organization=self.org_b,
            role=User.ROLE_ADMIN,
        )

    def tearDown(self):
        cache.clear()

    def test_general_limit_is_isolated_per_organization(self):
        throttle_rates = {'tenant': '2/minute', 'tenant_ai': '1/minute'}
        with patch.dict(TenantRateThrottle.THROTTLE_RATES, throttle_rates):
            self.client.force_authenticate(self.user_a)
            self.assertEqual(self.client.get('/api/v1/leads/').status_code, 200)
            self.assertEqual(self.client.get('/api/v1/leads/').status_code, 200)
            self.assertEqual(self.client.get('/api/v1/leads/').status_code, 429)

            self.client.force_authenticate(self.user_b)
            self.assertEqual(self.client.get('/api/v1/leads/').status_code, 200)

    def test_heavy_campaign_actions_add_the_ai_throttle(self):
        view = CampaignViewSet()

        view.action = 'launch'
        self.assertEqual(
            [type(throttle) for throttle in view.get_throttles()],
            [TenantRateThrottle, TenantAIThrottle],
        )

        view.action = 'list'
        self.assertEqual(
            [type(throttle) for throttle in view.get_throttles()],
            [TenantRateThrottle],
        )


class TenantIsolationMiddlewareTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.organization = Organization.objects.create(name='Isolation Org')

    def test_warns_on_unscoped_tenant_query_in_debug(self):
        request = self.factory.get('/api/v1/leads/')

        def get_response(req):
            list(Lead.objects.all())
            return HttpResponse('ok')

        middleware = TenantIsolationMiddleware(get_response)
        with override_settings(DEBUG=True):
            with self.assertLogs('tenants.middleware', level='WARNING') as captured:
                response = middleware(request)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(any('Unscoped tenant query detected' in msg for msg in captured.output))

    def test_scoped_tenant_query_does_not_warn(self):
        request = self.factory.get('/api/v1/leads/')

        def get_response(req):
            list(Lead.objects.filter(organization=self.organization))
            return HttpResponse('ok')

        middleware = TenantIsolationMiddleware(get_response)
        with override_settings(DEBUG=True):
            with self.assertNoLogs('tenants.middleware', level='WARNING'):
                response = middleware(request)

        self.assertEqual(response.status_code, 200)

    def test_non_tenant_query_does_not_warn(self):
        request = self.factory.get('/api/v1/leads/')

        def get_response(req):
            list(Organization.objects.all())
            return HttpResponse('ok')

        middleware = TenantIsolationMiddleware(get_response)
        with override_settings(DEBUG=True):
            with self.assertNoLogs('tenants.middleware', level='WARNING'):
                response = middleware(request)

        self.assertEqual(response.status_code, 200)

    def test_debug_off_does_not_install_validator(self):
        request = self.factory.get('/api/v1/leads/')

        def get_response(req):
            list(Lead.objects.all())
            return HttpResponse('ok')

        middleware = TenantIsolationMiddleware(get_response)
        with override_settings(DEBUG=False):
            with self.assertNoLogs('tenants.middleware', level='WARNING'):
                response = middleware(request)

        self.assertEqual(response.status_code, 200)
