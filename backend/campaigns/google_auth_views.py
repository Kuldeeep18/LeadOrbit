"""
Google OAuth2 views for connecting Gmail accounts.

Architecture notes:
- The login view passes the logged-in user's ID via the `state` param so the
  anonymous callback can link the account to the correct user + org.
- We bypass TenantManager's auto-scoping by using _default_manager on the
  base model and explicit org assignment, since the callback request is
  unauthenticated (Google redirect).
"""
import logging
import requests
from urllib.parse import urlencode, urlparse
from datetime import timedelta

from django.core import signing
from django.conf import settings
from django.db import transaction
from django.shortcuts import redirect
from django.utils import timezone
from django.db.models import Q

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated

from users.models import User
from users.permissions import get_effective_role

from .models import Campaign, ConnectedEmailAccount

logger = logging.getLogger(__name__)

GOOGLE_OAUTH_STATE_SALT = 'leadorbit-google-oauth-state'
GOOGLE_OAUTH_STATE_MAX_AGE_SECONDS = 10 * 60
SAFE_CONNECTION_ERROR_MESSAGE = (
    'Connection test failed. Please verify host, port, and credentials.'
)


def _is_org_manager(user):
    return get_effective_role(user) in {User.ROLE_ADMIN, User.ROLE_MANAGER}


def _user_owns_account(user, account):
    if account.connected_by_id == user.id:
        return True
    return (
        account.connected_by_id is None
        and (account.email_address or '').lower() == (user.email or '').lower()
    )


def _owner_label(account):
    owner = getattr(account, 'connected_by', None)
    if not owner:
        return 'Unassigned / Organization'
    full_name = f"{getattr(owner, 'first_name', '') or ''} {getattr(owner, 'last_name', '') or ''}".strip()
    email = getattr(owner, 'email', '') or ''
    if full_name and email:
        return f"{full_name} ({email})"
    return email or full_name or 'Unknown owner'


def _connected_accounts_queryset_for_user(user):
    org = user.organization
    if not org:
        return ConnectedEmailAccount._default_manager.none()
    qs = (
        ConnectedEmailAccount._default_manager
        .filter(organization=org)
        .select_related('connected_by')
    )
    if _is_org_manager(user):
        return qs
    return qs.filter(
        Q(connected_by=user)
        | Q(connected_by__isnull=True, email_address__iexact=user.email)
    )


def _is_local_host(hostname: str) -> bool:
    return (hostname or '').lower() in {'localhost', '127.0.0.1'}


def _sanitize_frontend_base(request, candidate: str) -> str:
    """Return a safe absolute frontend origin or empty string."""
    raw = (candidate or '').strip().rstrip('/')
    if not raw:
        return ''

    try:
        parsed = urlparse(raw)
    except Exception:
        return ''

    if parsed.scheme not in {'http', 'https'} or not parsed.netloc:
        return ''

    candidate_host = (parsed.hostname or '').lower()
    request_host = (request.get_host() or '').split(':', 1)[0].lower()
    if _is_local_host(candidate_host) and not _is_local_host(request_host):
        return ''

    return f"{parsed.scheme}://{parsed.netloc}"


def _frontend_settings_redirect(request, preferred_frontend_base: str = '', **params):
    frontend_base = _sanitize_frontend_base(request, preferred_frontend_base)
    if not frontend_base:
        frontend_base = _sanitize_frontend_base(request, getattr(settings, 'FRONTEND_BASE_URL', ''))
    if not frontend_base:
        frontend_base = f"{request.scheme}://{request.get_host()}"
    query_string = urlencode(params)
    return redirect(f"{frontend_base}/settings.html?{query_string}")


def _serialize_connected_account(account):
    owner = getattr(account, 'connected_by', None)
    return {
        'id': str(account.id),
        'email': account.email_address,
        'provider': account.provider,
        'provider_display': account.get_provider_display(),
        'owner_label': _owner_label(account),
        'owner_email': owner.email if owner else None,
        'connected': True,
        'supports_smtp': bool(account.smtp_host and account.smtp_port),
        'supports_imap': bool(account.imap_host and account.imap_port),
    }


class CustomMailboxAccountSerializer(serializers.Serializer):
    email_address = serializers.EmailField()
    smtp_host = serializers.CharField(max_length=255)
    smtp_port = serializers.IntegerField(min_value=1, max_value=65535)
    smtp_username = serializers.CharField(max_length=255, required=False, allow_blank=True)
    smtp_password = serializers.CharField(required=False, allow_blank=True, write_only=True)
    smtp_use_tls = serializers.BooleanField(required=False, default=True)
    smtp_use_ssl = serializers.BooleanField(required=False, default=False)
    imap_host = serializers.CharField(max_length=255)
    imap_port = serializers.IntegerField(min_value=1, max_value=65535)
    imap_username = serializers.CharField(max_length=255, required=False, allow_blank=True)
    imap_password = serializers.CharField(required=False, allow_blank=True, write_only=True)
    imap_use_ssl = serializers.BooleanField(required=False, default=True)

    def validate(self, attrs):
        if attrs.get('smtp_use_ssl') and attrs.get('smtp_use_tls'):
            raise serializers.ValidationError(
                {'smtp_use_tls': 'Choose either SMTP SSL or STARTTLS, not both.'}
            )
        if not attrs.get('smtp_use_ssl') and not attrs.get('smtp_use_tls'):
            raise serializers.ValidationError(
                {'smtp_use_tls': 'Enable SMTP SSL or STARTTLS to protect credentials in transit.'}
            )

        email_address = attrs.get('email_address')
        attrs['smtp_username'] = (attrs.get('smtp_username') or email_address).strip()
        attrs['imap_username'] = (attrs.get('imap_username') or email_address).strip()

        smtp_password = (attrs.get('smtp_password') or '').strip()
        imap_password = (attrs.get('imap_password') or '').strip()
        if not smtp_password:
            raise serializers.ValidationError({'smtp_password': 'SMTP password is required.'})
        if not imap_password:
            raise serializers.ValidationError({'imap_password': 'IMAP password is required.'})

        attrs['smtp_password'] = smtp_password
        attrs['imap_password'] = imap_password
        attrs['email_address'] = email_address.strip().lower()
        return attrs


def _google_consent_url(request, user, frontend_origin_candidate=''):
    """Google consent screen URL whose signed state links the callback back to this user."""
    frontend_origin = _sanitize_frontend_base(request, frontend_origin_candidate)
    state_data = signing.dumps({
        'user_id': str(user.id),
        'org_id': str(user.organization_id),
        'frontend_origin': frontend_origin,
    }, salt=GOOGLE_OAUTH_STATE_SALT)

    params = {
        'client_id': settings.GOOGLE_CLIENT_ID,
        'redirect_uri': settings.GOOGLE_REDIRECT_URI,
        'response_type': 'code',
        'scope': ' '.join(settings.GOOGLE_SCOPES),
        'access_type': 'offline',   # gets us a refresh_token
        'prompt': 'consent',        # always show consent to get refresh_token
        'state': state_data,
    }
    return f"https://accounts.google.com/o/oauth2/v2/auth?{urlencode(params)}"


class GoogleOAuthStartView(APIView):
    """
    POST /api/v1/auth/google/start/
    Returns the Google consent URL for the signed-in user. The frontend calls
    this with its usual Authorization header and then navigates to the URL, so
    the access token never travels in a URL (where server logs and browser
    history would keep it).
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not settings.GOOGLE_CLIENT_ID or not settings.GOOGLE_CLIENT_SECRET:
            return Response(
                {'detail': 'Google sign-in is not configured on this server (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET).'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        url = _google_consent_url(request, request.user, request.data.get('frontend_origin', ''))
        logger.info(f"[OAuth Start] Issued Google consent URL for user {request.user.email}")
        return Response({'url': url})


class GoogleOAuthLoginView(APIView):
    """
    GET /api/v1/auth/google/login?token=<jwt>
    Redirects the user to Google's OAuth2 consent screen.

    Kept for older frontends: the JWT travels as a query parameter because this
    is a browser navigation. New code should use GoogleOAuthStartView instead.
    """
    permission_classes = [AllowAny]

    def get(self, request):
        from users.models import User
        from rest_framework_simplejwt.tokens import AccessToken

        user = None

        # Try authenticated user first (for API calls with Authorization header)
        if request.user and request.user.is_authenticated:
            user = request.user
        else:
            # Fall back to token in query param (browser navigation)
            token_str = request.GET.get('token')
            if token_str:
                try:
                    decoded = AccessToken(token_str)
                    user_id = decoded.get('user_id')
                    user = User.objects.all().get(id=user_id)
                    logger.info(f"[OAuth Login] Resolved user {user.email} from query token")
                except Exception as e:
                    logger.error(f"[OAuth Login] Failed to decode token from query: {e}")

        if not user:
            logger.error("[OAuth Login] No valid user found — cannot initiate OAuth")
            return _frontend_settings_redirect(request, google_auth='error', reason='not_logged_in')

        # Encode user identity in state so callback can link to correct user
        url = _google_consent_url(request, user, request.GET.get('frontend_origin', ''))
        logger.info(f"[OAuth Login] Redirecting user {user.email} to Google consent screen")
        return redirect(url)


class GoogleOAuthCallbackView(APIView):
    """
    GET /api/v1/auth/google/callback
    Receives the authorization code from Google and exchanges it for tokens.
    Stores the credentials in ConnectedEmailAccount.

    This endpoint is AllowAny because Google redirects the browser here.
    User identity is recovered from the `state` parameter.
    """
    permission_classes = [AllowAny]

    def get(self, request):
        state_raw = request.GET.get('state')
        frontend_origin = ''
        if state_raw:
            try:
                state_data = signing.loads(
                    state_raw,
                    salt=GOOGLE_OAUTH_STATE_SALT,
                    max_age=GOOGLE_OAUTH_STATE_MAX_AGE_SECONDS,
                )
                frontend_origin = _sanitize_frontend_base(request, state_data.get('frontend_origin', ''))
            except (signing.BadSignature, signing.SignatureExpired, TypeError):
                frontend_origin = ''

        oauth_error = request.GET.get('error')
        if oauth_error:
            # Example: error=access_denied when user is not in OAuth test users.
            logger.warning(f"[OAuth Callback] Google returned error={oauth_error}")
            return _frontend_settings_redirect(
                request,
                preferred_frontend_base=frontend_origin,
                google_auth='error',
                reason=f'google_{oauth_error}',
            )

        code = request.GET.get('code')

        if not code:
            logger.error("[OAuth Callback] No authorization code received")
            return _frontend_settings_redirect(
                request,
                preferred_frontend_base=frontend_origin,
                google_auth='error',
                reason='no_code',
            )

        # ── 1. Recover user identity from state ──────────────────────
        from users.models import User
        from tenants.models import Organization

        user = None
        org = None

        if state_raw:
            try:
                state_data = signing.loads(
                    state_raw,
                    salt=GOOGLE_OAUTH_STATE_SALT,
                    max_age=GOOGLE_OAUTH_STATE_MAX_AGE_SECONDS,
                )
                user_id = state_data.get('user_id')
                org_id = state_data.get('org_id')
                frontend_origin = _sanitize_frontend_base(request, state_data.get('frontend_origin', ''))
                logger.info(f"[OAuth Callback] State decoded: user_id={user_id}, org_id={org_id}")

                # Use .objects.all() on base manager to bypass tenant scoping
                try:
                    user = User.objects.all().get(id=user_id)
                    org = Organization.objects.get(id=org_id)
                    logger.info(f"[OAuth Callback] Resolved user={user.email}, org={org.name}")
                except (User.DoesNotExist, Organization.DoesNotExist) as e:
                    logger.warning(f"[OAuth Callback] Could not find user/org from state: {e}")
            except (signing.BadSignature, signing.SignatureExpired, KeyError, TypeError) as e:
                logger.warning(f"[OAuth Callback] Failed to parse state parameter: {e}")

        if not user or not org:
            logger.error("[OAuth Callback] No valid user/org from state — cannot link account")
            return _frontend_settings_redirect(
                request,
                preferred_frontend_base=frontend_origin,
                google_auth='error',
                reason='no_user',
            )

        # ── 2. Exchange authorization code for tokens ─────────────────
        try:
            token_response = requests.post('https://oauth2.googleapis.com/token', data={
                'code': code,
                'client_id': settings.GOOGLE_CLIENT_ID,
                'client_secret': settings.GOOGLE_CLIENT_SECRET,
                'redirect_uri': settings.GOOGLE_REDIRECT_URI,
                'grant_type': 'authorization_code',
            }, timeout=10)
        except requests.RequestException as e:
            logger.error(f"[OAuth Callback] Token exchange network error: {e}")
            return _frontend_settings_redirect(
                request,
                preferred_frontend_base=frontend_origin,
                google_auth='error',
                reason='network_error',
            )

        if token_response.status_code != 200:
            logger.error(f"[OAuth Callback] Token exchange failed with status={token_response.status_code}")
            return _frontend_settings_redirect(
                request,
                preferred_frontend_base=frontend_origin,
                google_auth='error',
                reason='token_exchange_failed',
            )

        tokens = token_response.json()
        access_token = tokens.get('access_token')
        refresh_token = tokens.get('refresh_token')

        logger.info(f"[OAuth Callback] Token exchange successful. refresh_token present: {bool(refresh_token)}")

        # ── 3. Get Gmail email address from Google ────────────────────
        try:
            userinfo_response = requests.get(
                'https://www.googleapis.com/oauth2/v2/userinfo',
                headers={'Authorization': f'Bearer {access_token}'},
                timeout=10,
            )
            google_email = userinfo_response.json().get('email')
        except requests.RequestException as e:
            logger.error(f"[OAuth Callback] Userinfo request failed: {e}")
            return _frontend_settings_redirect(
                request,
                preferred_frontend_base=frontend_origin,
                google_auth='error',
                reason='userinfo_failed',
            )

        if not google_email:
            logger.error("[OAuth Callback] Could not retrieve email from Google userinfo")
            return _frontend_settings_redirect(
                request,
                preferred_frontend_base=frontend_origin,
                google_auth='error',
                reason='no_email',
            )

        logger.info(f"[OAuth Callback] Google email resolved: {google_email}")

        # ── 4. Compute token expiry ───────────────────────────────────
        expires_in = tokens.get('expires_in', 3600)
        token_expiry = timezone.now() + timedelta(seconds=expires_in)

        # ── 5. Upsert ConnectedEmailAccount ───────────────────────────
        # CRITICAL: We must bypass TenantManager's auto-scoping since
        # the callback is unauthenticated (no tenant in thread-local).
        # Use the unscoped queryset via ._default_manager or explicit all().
        try:
            unscoped_qs = ConnectedEmailAccount._default_manager.all()

            # Primary ownership key: current user + organization.
            existing = unscoped_qs.filter(
                organization=org,
                connected_by=user,
                provider='GOOGLE',
                email_address__iexact=google_email,
            ).first()

            # Legacy fallback: account existed before per-user ownership was tracked.
            if not existing:
                existing = unscoped_qs.filter(
                    organization=org,
                    connected_by__isnull=True,
                    provider='GOOGLE',
                    email_address__iexact=google_email,
                ).first()

            if existing:
                # Update existing — preserve refresh_token if new one is empty
                existing.access_token = access_token
                if refresh_token:
                    existing.refresh_token = refresh_token
                existing.token_expiry = token_expiry
                existing.provider = 'GOOGLE'
                existing.connected_by = user
                fields = ['access_token', 'token_expiry', 'provider', 'connected_by', 'updated_at']
                if refresh_token:
                    fields.append('refresh_token')
                existing.save(update_fields=fields)
                action = 'updated'
                logger.info(
                    f"[OAuth Callback] Updated sender account: {google_email} "
                    f"for user={user.email} org={org.name}"
                )
            else:
                # Create new
                account = ConnectedEmailAccount(
                    email_address=google_email,
                    organization=org,
                    connected_by=user,
                    access_token=access_token,
                    refresh_token=refresh_token or '',
                    token_expiry=token_expiry,
                    provider='GOOGLE',
                    **ConnectedEmailAccount.initial_warmup_fields(org.global_daily_send_limit),
                )
                account.save()
                action = 'connected'
                logger.info(
                    f"[OAuth Callback] Created sender account: {google_email} "
                    f"for user={user.email} org={org.name} (id={account.id})"
                )

        except Exception as e:
            logger.exception(f"[OAuth Callback] Failed to save ConnectedEmailAccount: {e}")
            return _frontend_settings_redirect(
                request,
                preferred_frontend_base=frontend_origin,
                google_auth='error',
                reason='db_error',
            )

        # ── 6. Redirect back to frontend ──────────────────────────────
        return _frontend_settings_redirect(
            request,
            preferred_frontend_base=frontend_origin,
            google_auth=action,
            email=google_email,
        )


class ConnectedAccountsListView(APIView):
    """
    GET /api/v1/connected-accounts/
    Returns connected email accounts:
      - MEMBER (and legacy USER): own accounts only (+ legacy matching email).
      - MANAGER / ADMIN: all accounts belonging to the user's organization.

    POST /api/v1/connected-accounts/
    Creates or updates a custom SMTP/IMAP mailbox scoped to the user's organization.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        org = request.user.organization
        if not org:
            logger.warning(f"[ConnectedAccounts] User {request.user.email} has no organization")
            return Response([], status=status.HTTP_200_OK)

        accounts = (
            _connected_accounts_queryset_for_user(request.user)
            .order_by('-updated_at', '-created_at')
        )
        deduped = []
        seen = set()
        for account in accounts:
            key = (account.email_address.lower(), account.provider, account.connected_by_id)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(account)

        logger.info(f"[ConnectedAccounts] Found {len(deduped)} unique accounts for org {org.name}")

        data = [_serialize_connected_account(a) for a in deduped]
        return Response(data)

    def post(self, request):
        org = request.user.organization
        if not org:
            return Response(
                {'detail': 'Organization context is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = CustomMailboxAccountSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        payload = serializer.validated_data
        email_address = payload['email_address']

        with transaction.atomic():
            base_qs = ConnectedEmailAccount._default_manager.filter(
                organization=org,
                provider='CUSTOM',
                email_address__iexact=email_address,
            )

            # Resolve the caller's own target before checking other owners,
            # since separate users may own CUSTOM rows with the same email.
            owned_account = base_qs.filter(connected_by=request.user).first()

            # Never silently adopt an unassigned mailbox (especially one bound
            # to existing campaigns) merely because the caller's email matches.
            if not owned_account:
                legacy_account = base_qs.filter(connected_by__isnull=True).first()
                if legacy_account and (
                    not _is_org_manager(request.user)
                    or Campaign._default_manager.filter(connected_account=legacy_account).exists()
                ):
                    return Response(
                        {
                            'detail': (
                                'This mailbox is already registered without an active owner '
                                'or is linked to existing campaigns and cannot be silently claimed.'
                            )
                        },
                        status=status.HTTP_403_FORBIDDEN,
                    )

            # Prevent non-managers from overwriting another user's or shared mailbox.
            if not owned_account and not _is_org_manager(request.user):
                existing_other = base_qs.exclude(connected_by=request.user).first()
                if existing_other:
                    return Response(
                        {'detail': 'You do not have permission to modify this mailbox configuration.'},
                        status=status.HTTP_403_FORBIDDEN,
                    )

            mailbox_fields = {
                'access_token': '',
                'refresh_token': None,
                'token_expiry': None,
                'smtp_host': payload['smtp_host'].strip(),
                'smtp_port': payload['smtp_port'],
                'smtp_username': payload['smtp_username'],
                'smtp_password': payload['smtp_password'],
                'smtp_use_tls': payload.get('smtp_use_tls', True),
                'smtp_use_ssl': payload.get('smtp_use_ssl', False),
                'imap_host': payload['imap_host'].strip(),
                'imap_port': payload['imap_port'],
                'imap_username': payload['imap_username'],
                'imap_password': payload['imap_password'],
                'imap_use_ssl': payload.get('imap_use_ssl', True),
            }
            # The unique constraint is on Lower(email_address), so look the
            # existing mailbox up case-insensitively; an exact lookup would miss
            # it and the insert would hit an IntegrityError.
            account, created = ConnectedEmailAccount._default_manager.update_or_create(
                organization=org,
                connected_by=request.user,
                provider='CUSTOM',
                email_address__iexact=email_address,
                defaults={**mailbox_fields, 'email_address': email_address},
                create_defaults={
                    **mailbox_fields,
                    'email_address': email_address,
                    **ConnectedEmailAccount.initial_warmup_fields(org.global_daily_send_limit),
                },
            )

        return Response(
            _serialize_connected_account(account),
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class ConnectedAccountDetailView(APIView):
    """
    GET /api/v1/connected-accounts/<uuid:account_id>/
    DELETE /api/v1/connected-accounts/<uuid:account_id>/

    - Cross-tenant or non-existent account: HTTP 404.
    - Same-org account accessed/deleted by a MEMBER who does not own it: HTTP 403.
    - MANAGER / ADMIN: may view and disconnect any account in their organization.
    """
    permission_classes = [IsAuthenticated]

    def _get_org_account(self, request, account_id):
        org = request.user.organization
        if not org:
            return None
        return (
            ConnectedEmailAccount._default_manager
            .select_related('connected_by')
            .filter(id=account_id, organization=org)
            .first()
        )

    def get(self, request, account_id):
        account = self._get_org_account(request, account_id)
        if not account:
            return Response({'detail': 'Connected account not found.'}, status=status.HTTP_404_NOT_FOUND)

        if not _is_org_manager(request.user) and not _user_owns_account(request.user, account):
            return Response(
                {'detail': 'You do not have permission to access this connected account.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        return Response(_serialize_connected_account(account))

    def delete(self, request, account_id):
        account = self._get_org_account(request, account_id)
        if not account:
            return Response({'detail': 'Connected account not found.'}, status=status.HTTP_404_NOT_FOUND)

        if not _is_org_manager(request.user) and not _user_owns_account(request.user, account):
            return Response(
                {'detail': 'You do not have permission to disconnect this connected account.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        account.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
