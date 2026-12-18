"""Organization team operations with explicit tenant scoping."""

from datetime import timedelta
from urllib.parse import quote
from uuid import UUID

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core import signing
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from tenants.models import Organization
from .models import OrganizationInvite, User

INVITE_SALT = 'organization-team-invite'
INVITE_MAX_AGE = 24 * 60 * 60
INVALID_INVITE = 'This invitation is invalid, expired, or no longer available.'
MEMBER_ID_PATTERN = r'(?P<member_id>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})'


def members_for_admin(user, *, lock=False):
    # JWT authentication happens after tenant middleware; never rely on its scope.
    org_id = user.organization_id
    if lock:
        # Serialize all team writes in one organization, including concurrent
        # demotions/deactivations of different admins.
        get_object_or_404(Organization.objects.select_for_update(), pk=org_id)
    members = User.objects.filter(organization_id=org_id)
    if not members.filter(
        pk=user.pk, role=User.ROLE_ADMIN, is_active=True, is_email_verified=True,
    ).exists():
        raise PermissionDenied('Only active, verified organization admins can manage the team.')
    return members


@transaction.atomic
def create_invite(actor, email, role):
    members_for_admin(actor, lock=True)
    # User.email is globally unique. Never attach an existing account to a new
    # organization, or disclose which organization already owns an address.
    if User.objects.filter(email__iexact=email).exists():
        return None
    OrganizationInvite.objects.filter(
        organization_id=actor.organization_id, email__iexact=email, accepted_at__isnull=True,
    ).delete()
    return OrganizationInvite.objects.create(
        organization_id=actor.organization_id,
        email=email,
        role=role,
        created_by=actor,
        expires_at=timezone.now() + timedelta(seconds=INVITE_MAX_AGE),
    )


def send_invitation(invite):
    frontend_base = settings.FRONTEND_BASE_URL.rstrip('/')
    if not frontend_base:
        raise ValueError('FRONTEND_BASE_URL must be configured to send invitations.')
    token = signing.dumps(
        {'invite_id': str(invite.pk), 'organization_id': str(invite.organization_id)},
        salt=INVITE_SALT,
    )
    # A URL fragment is not sent in HTTP requests or referrers.
    link = f'{frontend_base}/accept-invite.html#token={quote(token, safe="")}'
    sent = send_mail(
        subject='You have been invited to join a LeadOrbit team',
        message=(
            f'You have been invited to join a LeadOrbit organization as {invite.role}.\n\n'
            f'Create your account using this single-use link within 24 hours:\n\n{link}\n\n'
            'If you were not expecting this invitation, you can ignore this email.'
        ),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[invite.email],
        fail_silently=False,
    )
    if sent != 1:
        raise RuntimeError('Invitation email was not sent.')


def accept_invite(token, password):
    try:
        payload = signing.loads(token, salt=INVITE_SALT, max_age=INVITE_MAX_AGE)
        invite_id = UUID(payload['invite_id'])
        org_id = UUID(payload['organization_id'])
    except (signing.BadSignature, KeyError, TypeError, ValueError, AttributeError):
        raise ValidationError({'detail': INVALID_INVITE}) from None

    try:
        with transaction.atomic():
            # Acquire locks in the same order as invite creation/role changes.
            if not Organization.objects.select_for_update().filter(pk=org_id).first():
                raise ValidationError({'detail': INVALID_INVITE})
            invite = OrganizationInvite.objects.select_for_update().filter(
                pk=invite_id, organization_id=org_id,
                accepted_at__isnull=True, expires_at__gt=timezone.now(),
            ).first()
            if invite is None or User.objects.filter(email__iexact=invite.email).exists():
                raise ValidationError({'detail': INVALID_INVITE})

            try:
                validate_password(password, User(email=invite.email))
            except DjangoValidationError as exc:
                raise ValidationError({'password': list(exc.messages)}) from exc

            User.objects.create_user(
                email=invite.email, password=password, organization_id=org_id,
                role=invite.role, is_email_verified=True,
            )
            now = timezone.now()
            OrganizationInvite.objects.filter(pk=invite.pk, organization_id=org_id).update(
                accepted_at=now, updated_at=now,
            )
    except IntegrityError:
        # An account with the same unique email could have been created concurrently
        # by registration or by accepting an invitation from another organization.
        raise ValidationError({'detail': INVALID_INVITE}) from None


@transaction.atomic
def change_member(actor, member_id, *, role=None, deactivate=False):
    members = members_for_admin(actor, lock=True)
    member = get_object_or_404(members.select_for_update(), pk=member_id)
    if role is not None and not member.is_active:
        raise ValidationError({'detail': 'Inactive members cannot change roles.'})

    removes_admin = deactivate or (role is not None and role != User.ROLE_ADMIN)
    if (
        removes_admin and member.role == User.ROLE_ADMIN and member.is_active
        and member.is_email_verified
        and not members.filter(
            role=User.ROLE_ADMIN, is_active=True, is_email_verified=True,
        ).exclude(pk=member.pk).exists()
    ):
        raise ValidationError({'detail': 'The last active organization admin cannot be removed or demoted.'})

    updates = {'is_active': False} if deactivate else {'role': role}
    members.filter(pk=member.pk).update(**updates, updated_at=timezone.now())
    for field, value in updates.items():
        setattr(member, field, value)
    return member
