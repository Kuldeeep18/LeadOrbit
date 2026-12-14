import threading
from django.core.exceptions import DisallowedHost
from django.db import models
from django.utils.deprecation import MiddlewareMixin

_thread_locals = threading.local()

def get_current_tenant():
    return getattr(_thread_locals, 'tenant', None)


class CustomDomainMiddleware(MiddlewareMixin):
    """
    Resolve verified custom tracking domains to their Organization and
    internally route tracking paths to the click-tracking endpoint.
    """
    _CLICK_ALIASES = {'/track/click', '/track/click/', '/c', '/c/'}

    def process_request(self, request):
        request.custom_domain_org = None
        try:
            raw_host = request.get_host()
        except (DisallowedHost, ValueError):
            return None

        hostname = raw_host.split(':', 1)[0].strip().rstrip('.').lower()
        if not hostname:
            return None

        from tenants.models import Organization

        org = Organization.objects.filter(
            custom_tracking_domain=hostname,
            custom_tracking_domain_verified=True,
        ).first()
        if org is None:
            return None

        request.custom_domain_org = org
        if request.path_info in self._CLICK_ALIASES:
            request.path_info = '/api/v1/clicks/track/'
        return None

class TenantMiddleware(MiddlewareMixin):
    """
    Middleware that reads the preferred organization from the User's session/token
    and sets it globally for the request thread so TenantModels can auto-filter.
    """
    def process_request(self, request):
        _thread_locals.tenant = None
        if hasattr(request, 'user') and request.user.is_authenticated:
            _thread_locals.tenant = request.user.organization

    def process_response(self, request, response):
        if hasattr(_thread_locals, 'tenant'):
            del _thread_locals.tenant
        return response

class TenantManagerMixin(models.Manager):
    """
    Custom manager that automatically filters all queries by the active tenant.
    """
    def get_queryset(self):
        tenant = get_current_tenant()
        if tenant:
            return super().get_queryset().filter(organization=tenant)
        return super().get_queryset()
