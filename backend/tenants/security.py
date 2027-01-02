"""
Security middleware for rate limiting and request hardening.
"""
import ipaddress
import logging
import threading
import time

from django.conf import settings
from django.core.cache import cache, caches
from django.core.cache.backends.redis import RedisCache
from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin

logger = logging.getLogger(__name__)


def _parse_ip(value):
    try:
        return ipaddress.ip_address((value or '').strip().strip('[]'))
    except ValueError:
        return None


# Set by Cloudflare's edge, which overwrites any client-supplied value. Render
# sits behind Cloudflare, and so does the Docker stack when it runs through a
# Cloudflare Tunnel; deploy/Caddyfile strips both headers from direct traffic.
TRUSTED_CLIENT_IP_HEADERS = ('HTTP_CF_CONNECTING_IP', 'HTTP_TRUE_CLIENT_IP')


def _canonical_client_ip(ip):
    """Use one rate-limit identity for every address within an IPv6 /64.

    IPv4 and IPv4-mapped IPv6 retain the same IPv4 identity. A network
    address has no IPv6 scope/zone suffix, so that cannot split buckets.
    """
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return f"{ipaddress.IPv6Network((ip, 64), strict=False).network_address}/64"
    return str(ip)


def _rate_limit_key_part(client_ip):
    """Keep IP-internal colons and the /64 marker out of cache key syntax."""
    return client_ip.replace(':', '_').replace('/', '_')


def get_client_ip(request):
    """
    Best-effort client IP for rate limiting.

    Without a Cloudflare header, use the right-most public address in
    X-Forwarded-For: proxies append the address they saw, while left-most
    entries are client-supplied and trivially spoofed.
    """
    for header in TRUSTED_CLIENT_IP_HEADERS:
        ip = _parse_ip(request.META.get(header))
        if ip:
            return _canonical_client_ip(ip)

    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
    for raw in reversed(forwarded.split(',')):
        ip = _parse_ip(raw)
        if ip and ip.is_global:
            return _canonical_client_ip(ip)
    remote = request.META.get('REMOTE_ADDR', '0.0.0.0')
    parsed = _parse_ip(remote)
    return _canonical_client_ip(parsed) if parsed else remote


def increment_window_counter(key, window):
    backend = caches['default']
    if isinstance(backend, RedisCache):
        # A separate EXISTS and INCR can recreate an expired key without a TTL.
        key = backend.make_and_validate_key(key)
        client = backend._cache.get_client(key, write=True)
        with client.pipeline(transaction=True) as transaction:
            transaction.set(key, 0, ex=window, nx=True)
            transaction.incr(key)
            return transaction.execute()[1]

    cache.add(key, 0, timeout=window)
    try:
        return cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=window)
        return 1


class RateLimitMiddleware(MiddlewareMixin):
    """
    Redis-backed (via Django cache) rate limiter for API endpoints with
    per-endpoint limits and graceful in-memory fallback if Redis is unavailable.
    """
    WINDOW_SECONDS = 60
    AUTH_PATH_PREFIXES = (
        '/api/v1/token/',
        '/api/v1/auth/register/',
        '/api/v1/auth/accept-invite/',
        '/api/v1/auth/login/',
        '/api/v1/auth/resend-verification/',
        '/api/v1/auth/verify-email/',
        '/api/v1/auth/google/login',
        '/api/v1/auth/google/callback',
    )
    # Fallback in-memory store used only when cache/Redis is unavailable
    _requests = {}
    _lock = threading.Lock()
    _last_sweep = 0.0

    def _get_limit_and_scope(self, path):
        if any(path.startswith(prefix) for prefix in self.AUTH_PATH_PREFIXES):
            limit = int(getattr(settings, 'AUTH_RATE_LIMIT_PER_MINUTE', 20) or 0)
            return limit, 'auth'
        limit = int(getattr(settings, 'API_RATE_LIMIT_PER_MINUTE', 100) or 0)
        return limit, 'api'

    def process_request(self, request):
        if not request.path.startswith('/api/'):
            return None

        max_requests, scope = self._get_limit_and_scope(request.path)
        if max_requests <= 0:
            return None

        ip = get_client_ip(request)
        client_key = _rate_limit_key_part(ip)
        cache_key = f"rl:{scope}:{client_key}"

        try:
            count = increment_window_counter(cache_key, self.WINDOW_SECONDS)
            limited = count > max_requests
        except Exception as exc:
            logger.warning("Redis/cache rate-limit error (%s); using in-memory fallback.", exc)
            limited = self._fallback_is_limited(f"{scope}:{client_key}", max_requests)

        if limited:
            logger.warning("Rate limit exceeded for IP: %s (scope=%s)", ip, scope)
            response = JsonResponse(
                {'error': 'Too many requests. Please slow down.'},
                status=429,
            )
            response['Retry-After'] = str(self.WINDOW_SECONDS)
            return response
        return None

    def _fallback_is_limited(self, key, max_requests):
        now = time.time()
        with self._lock:
            self._sweep_idle_clients(now)
            recent = [t for t in self._requests.get(key, []) if now - t < self.WINDOW_SECONDS]
            if len(recent) >= max_requests:
                self._requests[key] = recent
                return True
            recent.append(now)
            self._requests[key] = recent
            return False

    @classmethod
    def _sweep_idle_clients(cls, now):
        """Forget clients that have been quiet for a full window so memory stays bounded."""
        if now - cls._last_sweep < cls.WINDOW_SECONDS:
            return
        cls._last_sweep = now
        for ip in [ip for ip, stamps in cls._requests.items() if not stamps or now - stamps[-1] >= cls.WINDOW_SECONDS]:
            del cls._requests[ip]


class SecurityHeadersMiddleware(MiddlewareMixin):
    """
    Adds standard security headers to all responses.
    """
    def process_response(self, request, response):
        response['X-Content-Type-Options'] = 'nosniff'
        response['X-Frame-Options'] = 'DENY'
        response['X-XSS-Protection'] = '1; mode=block'
        response['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        response['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=()'
        return response
