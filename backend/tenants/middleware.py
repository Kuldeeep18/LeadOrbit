import logging
import re
from contextvars import ContextVar

from django.apps import apps
from django.conf import settings
from django.core.exceptions import DisallowedHost
from django.db import connection
from django.http import HttpResponseNotFound
from django.http.request import split_domain_port
from django.utils.deprecation import MiddlewareMixin

logger = logging.getLogger(__name__)
_tenant = ContextVar('tenant', default=None)
_in_request = ContextVar('in_tenant_request', default=False)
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
    return _tenant.get()


def set_current_tenant(tenant):
    _tenant.set(tenant)


def in_tenant_request():
    return _in_request.get()


class CustomDomainMiddleware(MiddlewareMixin):
    """
    Resolve verified custom tracking domains to their Organization,
    internally route tracking aliases, and block all non-tracking paths.

    Must be the first middleware: verified domains are not in ALLOWED_HOSTS, so
    any middleware that calls request.get_host() before this one would reject them.
    """
    # The slashless endpoints are aliases because the 404 below is returned
    # before CommonMiddleware could redirect them to the trailing slash.
    _CLICK_ALIASES = {'/track/click', '/track/click/', '/c', '/c/', '/api/v1/clicks/track'}
    _OPEN_ALIASES = {'/track/open', '/track/open/', '/o', '/o/', '/api/v1/opens/track'}
    _ALLOWED_TRACKING_PATHS = {'/api/v1/clicks/track/', '/api/v1/opens/track/'}

    def process_request(self, request):
        request.custom_domain_org = None
        try:
            raw_host = request.get_host()
            # Let WhiteNoise serve static files on allowed hosts without a database query.
            if request.path_info.startswith(settings.STATIC_URL):
                return None
        except DisallowedHost:
            # Not in ALLOWED_HOSTS, but it may be a verified tracking domain. Any
            # other host is left alone, so CommonMiddleware still answers 400.
            raw_host = request._get_raw_host()

        # Returns an empty domain when the Host header is malformed.
        hostname = split_domain_port(raw_host)[0].rstrip('.')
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

        if request.path_info not in self._ALLOWED_TRACKING_PATHS:
            return HttpResponseNotFound()

        # Accept this host for this request only; ALLOWED_HOSTS stays unchanged.
        request.get_host = lambda: raw_host
        return None

class TenantMiddleware:
    """Keep tenant state isolated and restore it even when a request fails."""

    sync_capable = True
    async_capable = False

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request_token = _in_request.set(True)
        tenant_token = _tenant.set(None)
        try:
            principal = getattr(request, '_force_auth_user', None)
            if principal is None:
                principal = getattr(request, 'user', None)
            if principal is not None and principal.is_authenticated:
                set_current_tenant(principal.organization)
            return self.get_response(request)
        finally:
            _tenant.reset(tenant_token)
            _in_request.reset(request_token)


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


