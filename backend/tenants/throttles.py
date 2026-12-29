import logging

from django.core.cache.backends.locmem import LocMemCache
from redis.exceptions import RedisError
from rest_framework.throttling import SimpleRateThrottle

logger = logging.getLogger(__name__)


class ResilientRateThrottle(SimpleRateThrottle):
    fallback = LocMemCache('tenant-throttles', {})

    def allow_request(self, request, view):
        try:
            return super().allow_request(request, view)
        except RedisError:
            logger.warning("Redis unavailable, using local %s throttle", self.scope)
            self.cache = self.fallback
            try:
                return super().allow_request(request, view)
            finally:
                del self.cache


class TenantRateThrottle(ResilientRateThrottle):
    scope = 'tenant'

    def get_cache_key(self, request, view):
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated:
            return None

        organization_id = getattr(user, 'organization_id', None)
        if organization_id is None:
            return None

        return self.cache_format % {
            'scope': self.scope,
            'ident': organization_id,
        }


class TenantAIThrottle(TenantRateThrottle):
    scope = 'tenant_ai'


class CampaignTestSendThrottle(ResilientRateThrottle):
    """Separate from campaign delivery quotas; limit test emails per caller."""

    scope = 'campaign_test_send'
    rate = '5/minute'

    def get_cache_key(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return None
        return self.cache_format % {'scope': self.scope, 'ident': user.pk}
