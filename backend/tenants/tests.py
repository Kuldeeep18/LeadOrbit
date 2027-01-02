import logging
import os
import runpy
import sys
import uuid
from types import SimpleNamespace
from unittest.mock import call, patch

from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from rest_framework.test import APITestCase

from backend import settings as backend_settings
from campaigns.views import CampaignViewSet
from leads.models import Lead
from tenants.middleware import TenantIsolationMiddleware
from tenants.models import Organization
from tenants.security import RateLimitMiddleware, SecurityHeadersMiddleware, get_client_ip
from tenants.throttles import CampaignTestSendThrottle, TenantAIThrottle, TenantRateThrottle
from users.models import User


class CacheSettingsTests(SimpleTestCase):
    def cache_config(self, testing=False, **env):
        argv = ['manage.py', 'test' if testing else 'runserver']
        with patch.dict(os.environ, {'DEBUG': 'True', **env}, clear=True), \
                patch.object(sys, 'argv', argv), patch('dotenv.load_dotenv'):
            return runpy.run_path(backend_settings.__file__)['CACHES']['default']

    def test_explicit_cache_wins_even_with_eager_tasks(self):
        for eager in ('true', 'false'):
            with self.subTest(eager=eager):
                config = self.cache_config(
                    CACHE_URL='rediss://cache:6379/2',
                    CELERY_BROKER_URL='redis://broker:6379/0',
                    CELERY_TASK_ALWAYS_EAGER=eager,
                )
                self.assertEqual(config['BACKEND'], 'django.core.cache.backends.redis.RedisCache')
                self.assertEqual(config['LOCATION'], 'rediss://cache:6379/2')
                self.assertEqual(config['OPTIONS']['socket_connect_timeout'], 1)
                self.assertEqual(config['OPTIONS']['socket_timeout'], 1)

    def test_non_eager_workers_share_configured_redis_broker(self):
        config = self.cache_config(
            CELERY_BROKER_URL='redis://broker:6379/0', CELERY_TASK_ALWAYS_EAGER='false',
        )
        self.assertEqual(config['BACKEND'], 'django.core.cache.backends.redis.RedisCache')
        self.assertEqual(config['LOCATION'], 'redis://broker:6379/0')

    def test_local_cache_without_redis_or_during_tests(self):
        for env in (
            {},
            {'CELERY_TASK_ALWAYS_EAGER': 'false'},
            {'CELERY_BROKER_URL': 'redis://broker:6379/0', 'CELERY_TASK_ALWAYS_EAGER': 'true'},
            {'CELERY_BROKER_URL': 'amqp://broker', 'CELERY_TASK_ALWAYS_EAGER': 'false'},
            {'testing': True, 'CACHE_URL': 'redis://cache:6379/2'},
        ):
            with self.subTest(env=env):
                config = self.cache_config(**env)
                self.assertEqual(config['BACKEND'], 'django.core.cache.backends.locmem.LocMemCache')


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

    @override_settings(
        API_RATE_LIMIT_PER_MINUTE=1,
        CACHES={'default': {
            'BACKEND': 'django.core.cache.backends.redis.RedisCache',
            'LOCATION': 'redis://localhost/2',
        }},
    )
    def test_expired_redis_counter_starts_a_new_timed_window(self):
        middleware = RateLimitMiddleware(lambda request: None)
        request = RequestFactory().get('/api/v1/leads/')
        with patch.object(cache._cache, 'get_client') as get_client:
            client = get_client.return_value
            transaction = client.pipeline.return_value.__enter__.return_value
            # SET NX succeeds again once the previous window has expired.
            transaction.execute.side_effect = [[None, 2], [True, 1]]
            self.assertEqual(middleware.process_request(request).status_code, 429)
            self.assertIsNone(middleware.process_request(request))

        key = get_client.call_args.args[0]
        self.assertEqual(client.pipeline.call_args_list, [call(transaction=True)] * 2)
        self.assertEqual(transaction.method_calls, [
            call.set(key, 0, ex=middleware.WINDOW_SECONDS, nx=True),
            call.incr(key),
            call.execute(),
        ] * 2)

    def test_per_endpoint_rate_limits(self):
        from django.test import RequestFactory, override_settings
        from tenants.security import RateLimitMiddleware

        rf = RequestFactory()
        mw = RateLimitMiddleware(lambda req: None)

        with override_settings(API_RATE_LIMIT_PER_MINUTE=5, AUTH_RATE_LIMIT_PER_MINUTE=2):
            self.assertIsNone(mw.process_request(rf.post('/api/v1/token/')))
            self.assertIsNone(mw.process_request(rf.post('/api/v1/token/')))
            blocked = mw.process_request(rf.post('/api/v1/token/'))
            self.assertIsNotNone(blocked)
            self.assertEqual(blocked.status_code, 429)

            self.assertIsNone(mw.process_request(rf.get('/api/v1/leads/')))

    def test_public_auth_endpoints_use_the_auth_rate_limit(self):
        from django.test import RequestFactory, override_settings
        from tenants.security import RateLimitMiddleware

        rf = RequestFactory()
        mw = RateLimitMiddleware(lambda req: None)

        paths = (
            '/api/v1/auth/resend-verification/',
            '/api/v1/auth/verify-email/',
            '/api/v1/auth/google/login',
            '/api/v1/auth/google/callback',
        )
        with override_settings(API_RATE_LIMIT_PER_MINUTE=5, AUTH_RATE_LIMIT_PER_MINUTE=2):
            for path in paths:
                with self.subTest(path=path):
                    from django.core.cache import cache
                    cache.clear()
                    RateLimitMiddleware._requests.clear()
                    self.assertIsNone(mw.process_request(rf.post(path)))
                    self.assertIsNone(mw.process_request(rf.post(path)))
                    blocked = mw.process_request(rf.post(path))
                    self.assertIsNotNone(blocked)
                    self.assertEqual(blocked.status_code, 429)

    def test_rate_limit_response_includes_retry_after_header(self):
        from unittest.mock import patch
        from django.test import RequestFactory, override_settings
        from tenants.security import RateLimitMiddleware

        rf = RequestFactory()
        mw = RateLimitMiddleware(lambda req: None)

        with override_settings(API_RATE_LIMIT_PER_MINUTE=1):
            with patch('tenants.security.cache.add', return_value=True), patch(
                'tenants.security.cache.incr', side_effect=[1, 2]
            ):
                self.assertIsNone(mw.process_request(rf.get('/api/v1/leads/')))
                blocked = mw.process_request(rf.get('/api/v1/leads/'))

        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked['Retry-After'], '60')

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

    def test_redis_failure_keeps_local_throttle_history(self):
        from redis.exceptions import ConnectionError

        for throttle in (TenantRateThrottle, TenantAIThrottle, CampaignTestSendThrottle):
            for operation in ('get', 'set'):
                with self.subTest(throttle=throttle, operation=operation):
                    user = SimpleNamespace(is_authenticated=True, organization_id=uuid.uuid4(), pk=uuid.uuid4())
                    request = self._request_for(user)
                    with patch.object(throttle, 'rate', '1/minute', create=True), patch.object(
                        cache, operation, side_effect=ConnectionError('Redis down')
                    ):
                        self.assertTrue(throttle().allow_request(request, None))
                        self.assertFalse(throttle().allow_request(request, None))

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

class IPv6ClientIpTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_trusted_headers_take_precedence_in_configured_order(self):
        request = self.factory.get(
            '/api/v1/leads/',
            HTTP_CF_CONNECTING_IP='2001:4860:abcd:42::1234',
            HTTP_TRUE_CLIENT_IP='81.97.145.24',
            HTTP_X_FORWARDED_FOR='1.1.1.1',
            REMOTE_ADDR='8.8.8.8',
        )
        self.assertEqual(get_client_ip(request), '2001:4860:abcd:42::/64')

    def test_invalid_first_trusted_header_uses_second(self):
        request = self.factory.get(
            '/api/v1/leads/',
            HTTP_CF_CONNECTING_IP='not-an-ip',
            HTTP_TRUE_CLIENT_IP='[2001:4860:abcd:42::9999]',
        )
        self.assertEqual(get_client_ip(request), '2001:4860:abcd:42::/64')

    def test_rightmost_global_xff_ignores_spoofed_leftmost_and_private_addresses(self):
        request = self.factory.get(
            '/api/v1/leads/',
            HTTP_X_FORWARDED_FOR=(
                '8.8.8.8, 2001:4860:abcd:42::100, '
                '2001:4860:abcd:43::5, 10.1.2.3, invalid'
            ),
            REMOTE_ADDR='172.18.0.5',
        )
        self.assertEqual(get_client_ip(request), '2001:4860:abcd:43::/64')

    def test_ipv6_forms_and_rotation_share_a_prefix(self):
        for raw in (
            '2001:4860:abcd:0042:0000:0000:0000:0001',
            '2001:4860:abcd:42::abcd',
            '[2001:4860:abcd:42:ffff:ffff:ffff:ffff]',
        ):
            with self.subTest(raw=raw):
                req = self.factory.get('/api/v1/leads/', HTTP_CF_CONNECTING_IP=raw)
                self.assertEqual(get_client_ip(req), '2001:4860:abcd:42::/64')

    def test_different_ipv6_subnets_remain_independent(self):
        first = self.factory.get(
            '/api/v1/', HTTP_CF_CONNECTING_IP='2001:4860:abcd:42::1'
        )
        second = self.factory.get(
            '/api/v1/', HTTP_CF_CONNECTING_IP='2001:4860:abcd:43::1'
        )
        self.assertNotEqual(get_client_ip(first), get_client_ip(second))

    def test_remote_addr_is_normalized_without_forwarding_headers(self):
        req = self.factory.get('/api/v1/', REMOTE_ADDR='2001:4860:abcd:42::123')
        self.assertEqual(get_client_ip(req), '2001:4860:abcd:42::/64')

    def test_ipv4_and_ipv4_mapped_ipv6_share_an_identity(self):
        for raw in ('81.97.145.24', '::ffff:81.97.145.24'):
            with self.subTest(raw=raw):
                req = self.factory.get('/api/v1/', HTTP_CF_CONNECTING_IP=raw)
                self.assertEqual(get_client_ip(req), '81.97.145.24')

    def test_ipv6_scope_suffix_does_not_create_distinct_buckets(self):
        for raw in ('fe80::1%eth0', 'fe80::2%eth1'):
            with self.subTest(raw=raw):
                req = self.factory.get('/api/v1/', HTTP_CF_CONNECTING_IP=raw)
                self.assertEqual(get_client_ip(req), 'fe80::/64')


class IPv6RateLimitMiddlewareTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.middleware = RateLimitMiddleware(lambda request: HttpResponse('OK'))
        self.old_requests = RateLimitMiddleware._requests
        self.old_sweep = RateLimitMiddleware._last_sweep
        RateLimitMiddleware._requests = {}
        RateLimitMiddleware._last_sweep = 0.0

    def tearDown(self):
        RateLimitMiddleware._requests = self.old_requests
        RateLimitMiddleware._last_sweep = self.old_sweep

    @override_settings(API_RATE_LIMIT_PER_MINUTE=2)
    def test_ipv6_rotation_in_same_subnet_shares_cache_quota(self):
        counts = {}
        keys = []

        def incr(key):
            keys.append(key)
            counts[key] = counts.get(key, 0) + 1
            return counts[key]

        addresses = (
            '2001:4860:abcd:42::1',
            '2001:4860:abcd:42::2',
            '2001:4860:abcd:42::3',
        )
        with patch('tenants.security.cache.add', return_value=True), patch(
            'tenants.security.cache.incr', side_effect=incr
        ):
            responses = [
                self.middleware.process_request(
                    self.factory.get('/api/v1/leads/', HTTP_CF_CONNECTING_IP=ip)
                )
                for ip in addresses
            ]

        self.assertIsNone(responses[0])
        self.assertIsNone(responses[1])
        self.assertEqual(responses[2].status_code, 429)
        self.assertEqual(len(set(keys)), 1)
        self.assertEqual(keys[0].split(':')[0:2], ['rl', 'api'])
        self.assertEqual(len(keys[0].split(':')), 3)

    @override_settings(API_RATE_LIMIT_PER_MINUTE=1)
    def test_distinct_subnets_have_independent_cache_quota(self):
        counts = {}

        def incr(key):
            counts[key] = counts.get(key, 0) + 1
            return counts[key]

        with patch('tenants.security.cache.add', return_value=True), patch(
            'tenants.security.cache.incr', side_effect=incr
        ):
            first = self.middleware.process_request(self.factory.get(
                '/api/v1/leads/', HTTP_CF_CONNECTING_IP='2001:4860:abcd:42::1'
            ))
            second = self.middleware.process_request(self.factory.get(
                '/api/v1/leads/', HTTP_CF_CONNECTING_IP='2001:4860:abcd:43::1'
            ))
        self.assertIsNone(first)
        self.assertIsNone(second)
        self.assertEqual(len(counts), 2)

    @override_settings(API_RATE_LIMIT_PER_MINUTE=2)
    def test_redis_failure_uses_same_ipv6_prefix_in_memory(self):
        addresses = (
            '2001:4860:abcd:42::1',
            '2001:4860:abcd:42::2',
            '2001:4860:abcd:42::3',
        )
        with patch('tenants.security.cache.add', side_effect=ConnectionError('down')):
            responses = [
                self.middleware.process_request(
                    self.factory.get('/api/v1/leads/', HTTP_CF_CONNECTING_IP=ip)
                )
                for ip in addresses
            ]
        self.assertIsNone(responses[0])
        self.assertIsNone(responses[1])
        self.assertEqual(responses[2].status_code, 429)
        self.assertEqual(len(RateLimitMiddleware._requests), 1)

    def test_idle_sweep_removes_expired_entries_but_preserves_recent_clients(self):
        mw = self.middleware
        with patch('tenants.security.time.time', return_value=1000.0):
            self.assertFalse(mw._fallback_is_limited('api:old', 2))
        with patch('tenants.security.time.time', return_value=1030.0):
            self.assertFalse(mw._fallback_is_limited('api:new', 2))
        with patch('tenants.security.time.time', return_value=1061.0):
            self.assertFalse(mw._fallback_is_limited('api:latest', 2))
        self.assertNotIn('api:old', RateLimitMiddleware._requests)
        self.assertIn('api:new', RateLimitMiddleware._requests)
        self.assertIn('api:latest', RateLimitMiddleware._requests)

    @override_settings(API_RATE_LIMIT_PER_MINUTE=0)
    def test_disabled_limit_skips_cache(self):
        with patch('tenants.security.cache.add') as add:
            response = self.middleware.process_request(self.factory.get('/api/v1/'))
        self.assertIsNone(response)
        add.assert_not_called()

    def test_non_api_routes_skip_rate_limit_cache(self):
        with patch('tenants.security.cache.add') as add:
            response = self.middleware.process_request(self.factory.get('/about/'))
        self.assertIsNone(response)
        add.assert_not_called()


class SecurityHeadersMiddlewareTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.middleware = SecurityHeadersMiddleware(
            lambda request: HttpResponse('OK')
        )

    def test_security_headers_are_set_on_success_responses(self):
        request = self.factory.get('/api/v1/leads/')
        response = HttpResponse('ok')
        response['X-Custom-Header'] = 'preserved'
        result = self.middleware.process_response(request, response)
        self.assertIs(result, response)
        self.assertEqual(result['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(result['X-Frame-Options'], 'DENY')
        self.assertEqual(result['X-XSS-Protection'], '1; mode=block')
        self.assertEqual(result['Referrer-Policy'],
                         'strict-origin-when-cross-origin')
        self.assertEqual(result['Permissions-Policy'],
                         'camera=(), microphone=(), geolocation=()')
        self.assertEqual(result['X-Custom-Header'], 'preserved')

    def test_security_headers_are_added_to_error_responses_and_non_api_pages(self):
        for path, status_code in (('/api/v1/token/', 429), ('/home/', 404)):
            with self.subTest(path=path, status_code=status_code):
                request = self.factory.get(path)
                response = HttpResponse(status=status_code)
                result = self.middleware.process_response(request, response)
                self.assertEqual(result.status_code, status_code)
                self.assertEqual(result['X-Content-Type-Options'], 'nosniff')
                self.assertEqual(result['X-Frame-Options'], 'DENY')


class JWTIsolationTests(APITestCase):
    def test_real_bearer_token_scopes_manager_and_rejects_foreign_lead(self):
        from rest_framework_simplejwt.tokens import RefreshToken
        from tenants.middleware import get_current_tenant
        org_a = Organization.objects.create(name='JWT A')
        org_b = Organization.objects.create(name='JWT B')
        user = User.objects.create_user(email='jwt-a@example.com', password='StrongPass123!', organization=org_a, role=User.ROLE_ADMIN)
        own = Lead.objects.create(organization=org_a, email='own@example.com')
        foreign = Lead.objects.create(organization=org_b, email='foreign@example.com')
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + str(RefreshToken.for_user(user).access_token))
        from leads.views import LeadViewSet
        # Deliberately remove view-level organization filtering to exercise
        # the manager independently, after real JWT authentication.
        with patch.object(LeadViewSet, 'get_queryset', lambda self: Lead.objects.all()):
            self.assertEqual(self.client.get(f'/api/v1/leads/{own.pk}/').status_code, 200)
            self.assertEqual(self.client.get(f'/api/v1/leads/{foreign.pk}/').status_code, 404)
        self.assertIsNone(get_current_tenant())

    def test_manager_fails_closed_inside_anonymous_request(self):
        from tenants.middleware import TenantMiddleware
        org = Organization.objects.create(name='Anonymous scope')
        Lead.objects.create(organization=org, email='private@example.com')
        def view(request):
            self.assertFalse(Lead.objects.exists())
            self.assertTrue(Lead.objects.all_tenants().exists())
            return HttpResponse('ok')
        TenantMiddleware(view)(RequestFactory().get('/'))

    def test_real_jwt_rejects_foreign_campaign_and_account_mutations(self):
        from campaigns.models import Campaign, ConnectedEmailAccount
        from rest_framework_simplejwt.tokens import RefreshToken
        org_a = Organization.objects.create(name='Mutation A')
        org_b = Organization.objects.create(name='Mutation B')
        user = User.objects.create_user(email='mutation-a@example.com', password='StrongPass123!', organization=org_a, role=User.ROLE_ADMIN)
        campaign = Campaign.objects.create(organization=org_b, name='Private campaign')
        account = ConnectedEmailAccount.objects.create(organization=org_b, email_address='private@example.com')
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + str(RefreshToken.for_user(user).access_token))
        self.assertEqual(self.client.get(f'/api/v1/campaigns/{campaign.pk}/').status_code, 404)
        self.assertEqual(self.client.delete(f'/api/v1/campaigns/{campaign.pk}/').status_code, 404)
        self.assertEqual(self.client.delete(f'/api/v1/connected-accounts/{account.pk}/').status_code, 404)
        self.assertTrue(Campaign.objects.all_tenants().filter(pk=campaign.pk).exists())
        self.assertTrue(ConnectedEmailAccount.objects.all_tenants().filter(pk=account.pk).exists())


class TenantContextCleanupTests(SimpleTestCase):
    def test_nested_request_restores_context_on_exception(self):
        from tenants.middleware import (
            TenantMiddleware, get_current_tenant, in_tenant_request,
            set_current_tenant,
        )

        outer = object()
        inner = object()

        def fail(request):
            self.assertTrue(in_tenant_request())
            self.assertIsNone(get_current_tenant())
            set_current_tenant(inner)
            raise RuntimeError('request failed')

        def respond(request):
            set_current_tenant(outer)
            with self.assertRaises(RuntimeError):
                TenantMiddleware(fail)(request)
            self.assertIs(get_current_tenant(), outer)
            self.assertTrue(in_tenant_request())
            return HttpResponse('ok')

        TenantMiddleware(respond)(RequestFactory().get('/'))
        self.assertIsNone(get_current_tenant())
        self.assertFalse(in_tenant_request())
