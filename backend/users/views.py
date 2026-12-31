import logging
from datetime import timedelta

from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from django.conf import settings
from django.db import transaction
from django.contrib.auth.password_validation import validate_password
from django.core import signing
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import send_mail
from django.utils import timezone
from tenants.net_security import is_safe_outgoing_webhook_url
from tenants.custom_domain import CustomDomainValidationError, normalize_tracking_domain, verify_cname_record
from tenants.models import Organization
from .models import OrganizationInvite, User
from .permissions import IsEmailVerified, IsOrgAdmin
from .serializers import (
    AcceptTeamInviteSerializer, OrganizationSerializer, RegisterSerializer,
    TeamInviteSerializer, TeamMemberSerializer, TeamRoleSerializer, UserSerializer,
)
from . import team
from rest_framework_simplejwt.tokens import RefreshToken

logger = logging.getLogger(__name__)

EMAIL_VERIFICATION_SALT = 'email-verification'
EMAIL_VERIFICATION_MAX_AGE = 60 * 60 * 24  # 24 hours


def generate_email_verification_token(user):
    return signing.dumps(
        {'user_id': str(user.id), 'email': user.email},
        salt=EMAIL_VERIFICATION_SALT,
    )


def send_verification_email(user):
    token = generate_email_verification_token(user)
    frontend_base = (getattr(settings, 'FRONTEND_BASE_URL', '') or '').strip().rstrip('/')
    if not frontend_base:
        raise ValueError('FRONTEND_BASE_URL is not configured.')
    verify_url = f"{frontend_base}/email-verification.html?token={token}"
    send_mail(
        subject='Verify your LeadOrbit email address',
        message=f'Click the link below to verify your email:\n\n{verify_url}',
        from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@leadorbit.local'),
        recipient_list=[user.email],
        fail_silently=False,
    )
    return token


class AuthViewSet(viewsets.GenericViewSet):
    @action(
        detail=False, methods=['get'], url_path='team-members',
        permission_classes=[IsAuthenticated, IsEmailVerified, IsOrgAdmin],
    )
    def team_members(self, request):
        members = team.members_for_admin(request.user).order_by('email', 'id')
        return Response(TeamMemberSerializer(members, many=True).data)

    @action(
        detail=False, methods=['post'], url_path='team-members/invite',
        permission_classes=[IsAuthenticated, IsEmailVerified, IsOrgAdmin],
    )
    def invite_team_member(self, request):
        serializer = TeamInviteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        invite = team.create_invite(request.user, **serializer.validated_data)
        if invite is not None:
            try:
                team.send_invitation(invite)
            except Exception:
                # Do not log the exception or token: email transport errors may
                # include message contents. Invalidate an undelivered invitation.
                OrganizationInvite.objects.filter(
                    pk=invite.pk, organization_id=request.user.organization_id,
                    accepted_at__isnull=True,
                ).delete()
                logger.warning('Unable to deliver organization invitation.')
                return Response(
                    {'detail': 'Invitation could not be sent. Please try again later.'},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
        return Response(
            {'detail': 'If the email is eligible, an invitation has been sent.'},
            status=status.HTTP_202_ACCEPTED,
        )

    @action(
        detail=False, methods=['patch'], url_path=f'team-members/{team.MEMBER_ID_PATTERN}',
        permission_classes=[IsAuthenticated, IsEmailVerified, IsOrgAdmin],
    )
    def update_team_member(self, request, member_id):
        serializer = TeamRoleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        member = team.change_member(request.user, member_id, **serializer.validated_data)
        return Response(TeamMemberSerializer(member).data)

    @action(
        detail=False, methods=['post'],
        url_path=f'team-members/{team.MEMBER_ID_PATTERN}/deactivate',
        permission_classes=[IsAuthenticated, IsEmailVerified, IsOrgAdmin],
    )
    def deactivate_team_member(self, request, member_id):
        member = team.change_member(request.user, member_id, deactivate=True)
        return Response(TeamMemberSerializer(member).data)

    @action(
        detail=False, methods=['post'], url_path='accept-invite',
        permission_classes=[AllowAny], authentication_classes=[],
    )
    def accept_team_invite(self, request):
        serializer = AcceptTeamInviteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        team.accept_invite(**serializer.validated_data)
        return Response(
            {'detail': 'Invitation accepted. You can now sign in.'},
            status=status.HTTP_201_CREATED,
        )

    @action(detail=False, methods=['post'], permission_classes=[AllowAny])
    def register(self, request):
        serializer = RegisterSerializer(data=request.data)
        if serializer.is_valid():
            user = serializer.save()
            email_sent = True
            try:
                send_verification_email(user)
            except Exception as exc:
                logger.warning('Failed to send verification email (%s)', type(exc).__name__)
                email_sent = False
            refresh = RefreshToken.for_user(user)
            return Response({
                'user': UserSerializer(user).data,
                'refresh': str(refresh),
                'access': str(refresh.access_token),
                'verification_email_sent': email_sent,
            }, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(
        detail=False,
        methods=['post'],
        url_path='resend-verification',
        permission_classes=[AllowAny],
    )
    def resend_verification(self, request):
        email = str((request.data or {}).get('email') or '').strip()
        if not email:
            return Response(
                {'detail': 'Email is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        user = User.objects.filter(email__iexact=email).first()
        if user and not user.is_email_verified:
            try:
                send_verification_email(user)
            except Exception as exc:
                logger.warning('Failed to resend verification email (%s)', type(exc).__name__)
        return Response(
            {'detail': 'If an unverified account exists for this email, a verification link has been sent.'},
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=['get'],
        url_path=r'verify-email/(?P<token>[^/]+)',
        permission_classes=[AllowAny],
    )
    def verify_email(self, request, token=None):
        try:
            payload = signing.loads(
                token,
                salt=EMAIL_VERIFICATION_SALT,
                max_age=EMAIL_VERIFICATION_MAX_AGE,
            )
        except (signing.SignatureExpired, signing.BadSignature):
            return Response(
                {'detail': 'Invalid or expired verification token.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.filter(
            id=payload.get('user_id'),
            email=payload.get('email'),
            is_active=True,
        ).first()
        if not user:
            return Response(
                {'detail': 'Invalid or expired verification token.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not user.is_email_verified:
            user.is_email_verified = True
            user.save(update_fields=['is_email_verified'])

        return Response(
            {'detail': 'Email verified successfully.', 'is_email_verified': True},
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=['get', 'patch'], permission_classes=[IsAuthenticated, IsEmailVerified])
    def me(self, request):
        if request.method == 'PATCH':
            payload = request.data
            if not isinstance(payload, dict):
                return Response(
                    {'detail': 'Request body must be a JSON object.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            new_password = payload.get('new_password')
            current_password = payload.get('current_password')
            if 'new_password' in payload and not isinstance(new_password, str):
                return Response(
                    {'new_password': ['This field must be a string.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if 'current_password' in payload and not isinstance(current_password, str):
                return Response(
                    {'current_password': ['This field must be a string.']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            organization_name = payload.get('organization_name')
            updates_made = False
            gemini_api_key = payload.get('gemini_api_key')
            has_ai_personalization = 'enable_ai_personalization' in payload
            enable_ai_personalization = payload.get('enable_ai_personalization')
            webhook_url = payload.get('webhook_url')
            webhook_secret = payload.get('webhook_secret')
            custom_tracking_domain = payload.get('custom_tracking_domain')
            organization = request.user.organization
            org_fields = []

            # Validate everything before saving anything, so a rejected request changes nothing.
            if any(
                value is not None
                for value in (
                    organization_name,
                    gemini_api_key,
                    enable_ai_personalization,
                    webhook_url,
                    webhook_secret,
                    custom_tracking_domain,
                )
            ):
                if not IsOrgAdmin().has_permission(request, self):
                    return Response(
                        {'detail': 'Only organization admins can update organization settings.'},
                        status=status.HTTP_403_FORBIDDEN,
                    )
            if organization_name is not None:
                clean_name = str(organization_name).strip()
                if not clean_name:
                    return Response(
                        {'organization_name': ['Organization name cannot be empty.']},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                organization.name = clean_name
                org_fields.append('name')
            if gemini_api_key is not None:
                # An empty string removes the saved key.
                organization.gemini_api_key = str(gemini_api_key).strip() or None
                org_fields.append('gemini_api_key')
            if has_ai_personalization:
                if not isinstance(enable_ai_personalization, bool):
                    return Response(
                        {'enable_ai_personalization': ['This field must be a boolean.']},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                organization.enable_ai_personalization = enable_ai_personalization
                org_fields.append('enable_ai_personalization')
            if webhook_url is not None:
                clean_webhook_url = str(webhook_url).strip()
                if clean_webhook_url and not is_safe_outgoing_webhook_url(clean_webhook_url):
                    return Response(
                        {'webhook_url': ['Webhook URL must be a valid public HTTP(S) URL.']},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                organization.webhook_url = clean_webhook_url
                org_fields.append('webhook_url')
            if webhook_secret is not None:
                # An empty string clears the saved secret.
                organization.webhook_secret = str(webhook_secret).strip()
                org_fields.append('webhook_secret')
            if custom_tracking_domain is not None:
                raw_domain = str(custom_tracking_domain).strip()
                if not raw_domain:
                    organization.custom_tracking_domain = None
                    organization.custom_tracking_domain_verified = False
                    organization.custom_tracking_domain_verified_at = None
                    org_fields.extend([
                        'custom_tracking_domain',
                        'custom_tracking_domain_verified',
                        'custom_tracking_domain_verified_at',
                    ])
                else:
                    try:
                        normalized_domain = normalize_tracking_domain(raw_domain)
                    except CustomDomainValidationError as exc:
                        return Response(
                            {'custom_tracking_domain': [str(exc)]},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    if (
                        Organization.objects.filter(custom_tracking_domain=normalized_domain)
                        .exclude(pk=organization.pk)
                        .exists()
                    ):
                        return Response(
                            {'custom_tracking_domain': ['This custom tracking domain is already in use.']},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    if organization.custom_tracking_domain != normalized_domain:
                        organization.custom_tracking_domain = normalized_domain
                        organization.custom_tracking_domain_verified = False
                        organization.custom_tracking_domain_verified_at = None
                        org_fields.extend([
                            'custom_tracking_domain',
                            'custom_tracking_domain_verified',
                            'custom_tracking_domain_verified_at',
                        ])

            if new_password:
                # A stolen access token alone must not be enough to take over the account.
                if not request.user.check_password(current_password or ''):
                    return Response(
                        {'current_password': ['Current password is incorrect.']},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                try:
                    validate_password(new_password, request.user)
                except DjangoValidationError as exc:
                    return Response({'new_password': list(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)

            if org_fields:
                organization.save(update_fields=org_fields)
                updates_made = True
            if new_password:
                request.user.set_password(new_password)
                request.user.save(update_fields=['password'])
                updates_made = True

            if not updates_made:
                return Response({'detail': 'No changes submitted.'}, status=status.HTTP_400_BAD_REQUEST)

        serializer = UserSerializer(request.user)
        return Response(serializer.data)

    @action(
        detail=False,
        methods=['post'],
        permission_classes=[IsAuthenticated, IsEmailVerified, IsOrgAdmin],
        url_path='verify-tracking-domain',
    )
    def verify_tracking_domain(self, request):
        organization = request.user.organization
        domain_to_verify = organization.custom_tracking_domain
        if not domain_to_verify:
            return Response(
                {'custom_tracking_domain': ['Save a custom tracking domain before verifying DNS.']},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            verify_cname_record(domain_to_verify)
        except CustomDomainValidationError as exc:
            Organization.objects.filter(
                pk=organization.pk,
                custom_tracking_domain=domain_to_verify,
            ).update(
                custom_tracking_domain_verified=False,
                custom_tracking_domain_verified_at=None,
            )
            return Response(
                {'custom_tracking_domain': [str(exc)]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        now = timezone.now()
        updated = Organization.objects.filter(
            pk=organization.pk,
            custom_tracking_domain=domain_to_verify,
        ).update(
            custom_tracking_domain_verified=True,
            custom_tracking_domain_verified_at=now,
        )
        if not updated:
            return Response(
                {
                    'custom_tracking_domain': [
                        'Custom tracking domain was changed during verification. Please verify again.'
                    ]
                },
                status=status.HTTP_409_CONFLICT,
            )
        organization.refresh_from_db()
        return Response(OrganizationSerializer(organization).data, status=status.HTTP_200_OK)

    @action(
        detail=False,
        methods=['delete'],
        permission_classes=[IsAuthenticated, IsEmailVerified, IsOrgAdmin],
        url_path='delete-organization',
    )
    def delete_organization(self, request):
        request.user.organization.delete()
        return Response(
            {'message': 'Organization successfully deleted.'},
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=['delete'], permission_classes=[IsAuthenticated], url_path='account')
    def account(self, request):
        confirmation_email = (request.data.get('email') if isinstance(request.data, dict) else None) or ''
        confirmation_email = str(confirmation_email).strip()

        if not confirmation_email:
            return Response(
                {'email': ['Confirmation email is required.']},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if confirmation_email.lower() != request.user.email.strip().lower():
            return Response(
                {'email': ['Confirmation email does not match your account email.']},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            if request.user.organization_id:
                Organization.objects.select_for_update().filter(
                    pk=request.user.organization_id
                ).first()
            user = User.objects.select_for_update().get(pk=request.user.pk)
            if (
                user.is_active
                and user.is_email_verified
                and user.role == User.ROLE_ADMIN
                and user.organization_id
                and not User.objects.filter(
                    organization_id=user.organization_id,
                    role=User.ROLE_ADMIN,
                    is_active=True,
                    is_email_verified=True,
                ).exclude(pk=user.pk).exists()
                and User.objects.filter(
                    organization_id=user.organization_id, is_active=True
                ).exclude(pk=user.pk).exists()
            ):
                return Response(
                    {'detail': 'You are the last active admin of this organization. Transfer admin rights to another member or delete the organization before deactivating your account.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            update_fields = ['is_active']
            user.is_active = False
            if not user.deletion_scheduled_at:
                user.deletion_scheduled_at = timezone.now() + timedelta(days=30)
                update_fields.append('deletion_scheduled_at')
            user.save(update_fields=update_fields)

        return Response(
            {'message': 'Account scheduled for deletion in 30 days.'},
            status=status.HTTP_200_OK,
        )

