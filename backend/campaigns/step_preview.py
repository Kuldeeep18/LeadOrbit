"""Resolve saved email steps and deliver isolated, self-addressed test messages."""

import hashlib
import json

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied, ValidationError

from .email_rendering import render_step_preview
from .gmail_service import send_gmail
from .mailbox_service import send_smtp_email
from .models import ConnectedEmailAccount, SequenceStep

SUPPORTED_PROVIDERS = ('GOOGLE', 'CUSTOM', 'SMTP')
SENDER_ERROR = 'Select and save a supported sender account that belongs to you before sending a test.'


def get_preview_account(campaign, user):
    # A campaign may refer to a formerly connected or another user's mailbox.
    # Match the same ownership rules as CampaignSerializer, not just tenant ID.
    return ConnectedEmailAccount.objects.filter(
        pk=campaign.connected_account_id,
        organization_id=user.organization_id,
        provider__in=SUPPORTED_PROVIDERS,
    ).filter(
        Q(connected_by=user)
        | Q(connected_by__isnull=True, email_address__iexact=user.email),
    ).first()


def prepare_step_preview(campaign, user, step_id, sample_lead=None):
    if not user.is_active or not user.is_email_verified:
        raise PermissionDenied('Only active users with verified email addresses can preview or send tests.')

    step = get_object_or_404(
        SequenceStep.objects.filter(organization_id=user.organization_id, campaign_id=campaign.pk),
        pk=step_id,
    )
    if step.channel_type != 'EMAIL':
        raise ValidationError({'detail': 'Only email sequence steps can be previewed or test-sent.'})

    try:
        validate_email(user.email)
    except DjangoValidationError:
        raise ValidationError({'detail': 'Your account must have a valid verified email address.'}) from None

    account = get_preview_account(campaign, user)
    rendered = render_step_preview(step, sample_lead)
    # Bind the digest to the content and delivery context. A UI can ensure the
    # saved template and sender have not changed between preview and delivery.
    digest_data = [
        str(step.pk), str(account.pk) if account else None,
        account.email_address if account else None, account.provider if account else None, user.email,
        rendered['subject'], rendered['html'],
    ]
    digest = hashlib.sha256(json.dumps(digest_data, ensure_ascii=False).encode('utf-8')).hexdigest()
    return {
        **rendered,
        'step_id': str(step.pk),
        'recipient': user.email,
        'sender': account.email_address if account else None,
        'can_send': account is not None,
        'send_unavailable_reason': None if account else SENDER_ERROR,
        'preview_digest': digest,
    }, account


def dispatch_test_email(account, preview):
    """Use the selected transport directly; never call send_email_step or its quotas."""
    if account.provider == 'GOOGLE':
        result = send_gmail(
            account, preview['recipient'], preview['subject'], preview['html'], is_test=True,
        )
    else:
        result = send_smtp_email(
            account, preview['recipient'], preview['subject'], preview['html'], is_test=True,
        )
    if not result:
        raise RuntimeError('Email provider did not confirm dispatch.')
