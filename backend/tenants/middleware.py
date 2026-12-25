import logging
import re
import threading

from django.apps import apps
from django.conf import settings
from django.core.exceptions import DisallowedHost
from django.db import connection
from django.utils.deprecation import MiddlewareMixin

logger = logging.getLogger(__name__)
_thread_locals = threading.local()
_TENANT_TABLES = None
_TENANT_QUERY_PATTERN = re.compile(r"^\s*(select|update|delete)\b", re.IGNORECASE)
_WHERE_PATTERN = re.compile(r"\bwhere\b", re.IGNORECASE)


def get_tenant_model_tables():
    """Return DB table names for concrete models inheriting TenantModel."""
    global _TENANT_TABLES
    if _TENANT_TABLES is None:
        from tenants.models import TenantModel

        tables = set()
        for model in apps.get_models():
            try:
                is_tenant_model = issubclass(model, TenantModel) and not model._meta.abstract
            except Exception:
                continue
            if is_tenant_model:
                tables.add(model._meta.db_table)
        _TENANT_TABLES = frozenset(tables)
    return _TENANT_TABLES


class TenantQueryIsolationValidator:
    """Warn when tenant-table queries are missing an organization_id WHERE filter."""

    def __call__(self, execute, sql, params, many, context):
        try:
            self._check(sql)
        except Exception:
            logger.debug("Tenant isolation validator could not inspect query.", exc_info=True)
        return execute(sql, params, many, context)

    def _check(self, sql):
        statement = sql or ""
        if not _TENANT_QUERY_PATTERN.match(statement):
            return

        lowered = statement.lower()
        matched_tables = [table for table in get_tenant_model_tables() if table.lower() in lowered]
        if not matched_tables:
            return

        where_match = _WHERE_PATTERN.search(lowered)
        where_clause = lowered[where_match.start():] if where_match else ""
        if "organization_id" in where_clause:
            return

        logger.warning(
            "Unscoped tenant query detected for table(s): %s. SQL: %s",
            ", ".join(sorted(matched_tables)),
            statement,
        )


def get_current_tenant():
    return getattr(_thread_locals, 'tenant', None)


def set_current_tenant(tenant):
    _thread_locals.tenant = tenant


def in_tenant_request():
    return getattr(_thread_locals, 'in_request', False)


class CustomDomainMiddleware(MiddlewareMixin):
    """
    Resolve verified custom tracking domains to their Organization and
    internally route tracking paths to the click-tracking endpoint.
    """
    _CLICK_ALIASES = {'/track/click', '/track/click/', '/c', '/c/'}
    _OPEN_ALIASES = {'/track/open', '/track/open/', '/o', '/o/'}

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
        elif request.path_info in self._OPEN_ALIASES:
            request.path_info = '/api/v1/opens/track/'
        return None

class TenantMiddleware(MiddlewareMixin):
    """
    Middleware that reads the preferred organization from the User's session/token
    and sets it globally for the request thread so TenantModels can auto-filter.
    """
    def process_request(self, request):
        _thread_locals.in_request = True
        _thread_locals.tenant = None
        if hasattr(request, 'user') and request.user.is_authenticated:
            _thread_locals.tenant = request.user.organization
        # DRF's test client supplies an already authenticated principal here.
        # This is a server-side request attribute, not a client header.
        forced_user = getattr(request, '_force_auth_user', None)
        if forced_user is not None and forced_user.is_authenticated:
            set_current_tenant(forced_user.organization)

    def process_response(self, request, response):
        if hasattr(_thread_locals, 'tenant'):
            del _thread_locals.tenant
        _thread_locals.in_request = False
        return response

class TenantIsolationMiddleware(MiddlewareMixin):
    """Install the tenant-query validator during DEBUG requests only."""

    def process_request(self, request):
        request._tenant_isolation_wrapper = None
        if not getattr(settings, 'DEBUG', False):
            return None
        wrapper = connection.execute_wrapper(TenantQueryIsolationValidator())
        wrapper.__enter__()
        request._tenant_isolation_wrapper = wrapper
        return None

    def process_response(self, request, response):
        wrapper = getattr(request, '_tenant_isolation_wrapper', None)
        if wrapper is not None:
            wrapper.__exit__(None, None, None)
            request._tenant_isolation_wrapper = None
        return response

    def process_exception(self, request, exception):
        self.process_response(request, None)
        return None


