import hashlib
import hmac
import ipaddress
import json
import logging
import socket
import time
import urllib.parse
import uuid

import requests
from datetime import timedelta

from bs4 import BeautifulSoup
from celery import shared_task
from django.conf import settings as django_settings
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone
from redis.exceptions import RedisError

from tenants.security import increment_window_counter
from .ai import analyze_reply, _fallback_classify_reply, personalize_email, VALID_REPLY_CLASSIFICATIONS
from .email_rendering import plain_text_to_html
from .gmail_service import (
    build_unsubscribe_url,
    check_for_replies,
    find_gmail_bounce_candidates,
    mark_gmail_message_as_read,
    send_gmail,
)
from .mailbox_service import (
    find_imap_bounce_candidates,
    mark_imap_message_as_read,
    send_smtp_email,
)
from .notifications import notify_email_bounced
from .models import (
    MAILBOX_WARMUP_LIMITS,
    Campaign,
    CampaignDailySendCount,
    CampaignLead,
    ConnectedEmailAccount,
    DailySendCount,
    MailboxDailySendCount,
    SequenceStep,
)
from .utils import generate_click_token, generate_open_token
from leads.models import BlockedDomain, normalize_domain
from tenants.models import Organization

logger = logging.getLogger(__name__)
TRACKABLE_LINK_SCHEMES = ('http', 'https')


from tenants.net_security import resolve_webhook_target, post_pinned_webhook


@shared_task(bind=True, max_retries=3)
def dispatch_outgoing_webhook(self, org_id, event_type, payload):
    """POST a signed campaign event to the organization's configured webhook."""
    try:
        organization = Organization.objects.only('webhook_url', 'webhook_secret').get(pk=org_id)
    except Organization.DoesNotExist:
        logger.warning("Skipping outgoing webhook for missing organization %s", org_id)
        return {'status': 'skipped', 'reason': 'organization_not_found'}

    webhook_url = (organization.webhook_url or '').strip()
    secret = organization.webhook_secret or ''
    if not webhook_url or not secret:
        return {'status': 'skipped', 'reason': 'webhook_not_configured'}
    target = resolve_webhook_target(webhook_url)
    if target is None:
        logger.warning("Rejected unsafe outgoing webhook URL for organization %s", org_id)
        return {'status': 'rejected', 'reason': 'unsafe_webhook_url'}

    body = {
        'event_type': event_type,
        'timestamp': payload.get('timestamp') or timezone.now().isoformat(),
        'data': payload,
    }
    serialized_body = json.dumps(
        body,
        separators=(',', ':'),
        sort_keys=True,
    ).encode('utf-8')
    signature = hmac.new(
        secret.encode('utf-8'),
        serialized_body,
        hashlib.sha256,
    ).hexdigest()

    headers = {
        'Content-Type': 'application/json',
        'X-LeadOrbit-Signature': f'sha256={signature}',
        'User-Agent': 'LeadOrbit-Webhook/1.0',
    }

    try:
        response = post_pinned_webhook(
            webhook_url, target,
            data=serialized_body,
            headers=headers,
            timeout=10,
            allow_redirects=False,
        )
    except (requests.ConnectionError, requests.Timeout) as exc:
        logger.warning(
            "Outgoing webhook connection failed for organization %s (attempt %s/4)",
            org_id,
            self.request.retries + 1,
        )
        raise self.retry(
            exc=exc,
            countdown=2 ** (self.request.retries + 1),
        )

    if 500 <= response.status_code < 600:
        error = requests.HTTPError(f'Webhook endpoint returned HTTP {response.status_code}')
        raise self.retry(
            exc=error,
            countdown=2 ** (self.request.retries + 1),
        )
    if response.status_code >= 300:
        logger.warning(
            "Outgoing webhook did not receive a successful response for organization %s (HTTP %s)",
            org_id,
            response.status_code,
        )
        return {'status': 'failed', 'status_code': response.status_code}

    return {'status': 'sent', 'status_code': response.status_code}


def _queue_outgoing_webhook(campaign_lead, event_type, now=None):
    """Queue a minimal lead/campaign event payload without blocking event tracking."""
    now = now or timezone.now()
    payload = {
        'timestamp': now.isoformat(),
        'lead': {
            'id': str(campaign_lead.lead_id),
            'email': campaign_lead.lead.email,
            'first_name': campaign_lead.lead.first_name or '',
            'last_name': campaign_lead.lead.last_name or '',
            'company': campaign_lead.lead.company or '',
        },
        'campaign': {
            'id': str(campaign_lead.campaign_id),
            'name': campaign_lead.campaign.name,
        },
    }
    try:
        dispatch_outgoing_webhook.delay(
            str(campaign_lead.organization_id),
            event_type,
            payload,
        )
    except Exception:
        logger.exception(
            "Unable to queue outgoing webhook event %s for campaign lead %s",
            event_type,
            campaign_lead.pk,
        )


def _get_campaign_steps(campaign):
    """
    Returns ordered steps for a campaign.
    Querying fresh steps avoids stale in-memory references after
    campaign saves that delete and recreate sequence steps.
    """
    return list(
        SequenceStep.objects.all_tenants().filter(
            campaign=campaign
        ).order_by("step_order")
    )

def _get_campaign_raw_steps(campaign):
    settings = campaign.settings if isinstance(campaign.settings, dict) else {}
    raw_steps = settings.get('steps')
    return raw_steps if isinstance(raw_steps, list) else []


def _coerce_int(value):
    try:
        if value is None or value == '':
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _get_step_metadata(raw_steps, step_order):
    index = step_order - 1
    if index < 0 or index >= len(raw_steps):
        return {}

    raw_step = raw_steps[index]
    if not isinstance(raw_step, dict):
        return {}

    condition_branch = str(raw_step.get('condition_branch') or '').strip().lower()
    if condition_branch not in {'yes', 'no'}:
        condition_branch = None

    return {
        'channel_type': str(raw_step.get('type') or raw_step.get('channel_type') or '').strip().upper(),
        'condition_branch': condition_branch,
        'condition_parent_index': _coerce_int(raw_step.get('condition_parent_index')),
    }


def _find_branch_step_order(raw_steps, condition_step_order, branch):
    target_branch = str(branch or '').strip().lower()
    if target_branch not in {'yes', 'no'}:
        return None

    condition_index = condition_step_order - 1
    for index, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, dict):
            continue
        parent_index = _coerce_int(raw_step.get('condition_parent_index'))
        branch_value = str(raw_step.get('condition_branch') or '').strip().lower()
        if parent_index == condition_index and branch_value == target_branch:
            return index + 1

    return None


def _campaign_has_condition_reply_yes_branch(campaign):
    raw_steps = _get_campaign_raw_steps(campaign)
    for index in range(len(raw_steps)):
        step_meta = _get_step_metadata(raw_steps, index + 1)
        if step_meta.get('channel_type') != 'CONDITION_REPLY':
            continue
        if _find_branch_step_order(raw_steps, index + 1, 'yes'):
            return True
    return False


def _campaign_stops_on_reply(campaign):
    settings = campaign.settings if isinstance(campaign.settings, dict) else {}
    # Fail safe: only an explicit boolean False disables stopping.
    return settings.get('stop_on_reply', True) is not False


def _activate_step(clead, step, now=None):
    now = now or timezone.now()
    clead.current_step = step
    clead.next_execution_time = now + timedelta(minutes=max(step.delay_minutes, 0))
    clead.sending_claimed_at = None
    clead.sending_claim_token = None
    clead.status = 'ACTIVE'
    clead.save(
        update_fields=[
            'current_step',
            'next_execution_time',
            'sending_claimed_at',
            'sending_claim_token',
            'status',
        ]
    )


def _maybe_mark_campaign_completed(campaign):
    if campaign.status == 'COMPLETED':
        return

    enrollments = CampaignLead.objects.all_tenants().filter(
        campaign_id=campaign.id, organization_id=campaign.organization_id,
    )
    if not enrollments.exists():
        return

    terminal_statuses = ['FINISHED', 'REPLIED', 'BOUNCED', 'SKIPPED']
    has_unfinished = enrollments.exclude(status__in=terminal_statuses).exists()
    if has_unfinished:
        return

    campaign.status = 'COMPLETED'
    campaign.save(update_fields=['status'])
    logger.info(f"Campaign marked COMPLETED: {campaign.id}")


def _mark_campaign_lead_bounced(
    clead,
    now=None,
    bounce_type=None,
    bounce_code=None,
    bounce_reason=None,
):
    now = now or timezone.now()
    was_bounced = clead.status == 'BOUNCED'

    update_fields = []
    if clead.status != 'BOUNCED':
        clead.status = 'BOUNCED'
        update_fields.append('status')
    if clead.current_step_id is not None:
        clead.current_step = None
        update_fields.append('current_step')
    if clead.next_execution_time is not None:
        clead.next_execution_time = None
        update_fields.append('next_execution_time')
    if clead.sending_claimed_at is not None:
        clead.sending_claimed_at = None
        update_fields.append('sending_claimed_at')
    if clead.sending_claim_token is not None:
        clead.sending_claim_token = None
        update_fields.append('sending_claim_token')
    if bounce_type and clead.bounce_type != bounce_type:
        clead.bounce_type = bounce_type
        update_fields.append('bounce_type')
    if bounce_code and clead.bounce_code != bounce_code:
        clead.bounce_code = bounce_code
        update_fields.append('bounce_code')
    if bounce_reason and clead.bounce_reason != bounce_reason:
        clead.bounce_reason = bounce_reason
        update_fields.append('bounce_reason')

    if update_fields:
        clead.save(update_fields=update_fields)

    if not was_bounced:
        notify_email_bounced(clead.organization_id, clead.lead.email)
    _maybe_mark_campaign_completed(clead.campaign)
    logger.info(
        "Bounce detected for %s in campaign %s at %s (type=%s, code=%s)",
        clead.lead.email,
        clead.campaign.name,
        now.isoformat(),
        clead.bounce_type or 'unknown',
        clead.bounce_code or 'unknown',
    )
    return not was_bounced


def _get_branch_ancestors(raw_steps, step_order):
    """Return {condition_index: branch} for every ancestor condition of step_order."""
    ancestors = {}
    visited_orders = set()
    current_order = step_order

    while current_order not in visited_orders:
        visited_orders.add(current_order)
        meta = _get_step_metadata(raw_steps, current_order)
        branch = meta.get('condition_branch')
        parent_index = meta.get('condition_parent_index')
        if not branch or parent_index is None:
            break
        if parent_index < 0 or parent_index >= len(raw_steps):
            break
        if parent_index in ancestors:
            break
        ancestors[parent_index] = branch
        current_order = parent_index + 1

    return ancestors


def _has_conflicting_branch_ancestor(completed_ancestors, candidate_ancestors):
    for condition_index, branch in completed_ancestors.items():
        candidate_branch = candidate_ancestors.get(condition_index)
        if candidate_branch and candidate_branch != branch:
            return True
    return False


def _advance_to_next_step(clead, completed_step, now=None):
    now = now or timezone.now()
    raw_steps = _get_campaign_raw_steps(clead.campaign)
    completed_ancestors = _get_branch_ancestors(raw_steps, completed_step.step_order)

    next_step = None
    steps = _get_campaign_steps(clead.campaign)

    for candidate in steps:
        if candidate.step_order <= completed_step.step_order:
            continue
        if completed_ancestors:
            candidate_ancestors = _get_branch_ancestors(raw_steps, candidate.step_order)
            if _has_conflicting_branch_ancestor(completed_ancestors, candidate_ancestors):
                continue
        next_step = candidate
        break

    if next_step:
        _activate_step(clead, next_step, now=now)
        return

    clead.current_step = None
    clead.next_execution_time = None
    clead.sending_claimed_at = None
    clead.sending_claim_token = None
    clead.status = 'FINISHED'
    clead.finished_at = timezone.now()
    clead.save(
        update_fields=[
            'current_step',
            'next_execution_time',
            'sending_claimed_at',
            'sending_claim_token',
            'status',
            'finished_at',
        ]
    )
    _maybe_mark_campaign_completed(clead.campaign)


def _advance_after_reply_without_yes_branch(clead, completed_step, now=None):
    """
    Continue after a positive reply condition without entering its no-reply branch.
    """
    now = now or timezone.now()
    raw_steps = _get_campaign_raw_steps(clead.campaign)
    condition_index = completed_step.step_order - 1
    completed_ancestors = _get_branch_ancestors(raw_steps, completed_step.step_order)

    next_step = None
    for candidate in _get_campaign_steps(clead.campaign):
        if candidate.step_order <= completed_step.step_order:
            continue
        candidate_ancestors = _get_branch_ancestors(raw_steps, candidate.step_order)
        if condition_index in candidate_ancestors:
            continue
        if _has_conflicting_branch_ancestor(completed_ancestors, candidate_ancestors):
            continue
        next_step = candidate
        break
    if next_step:
        _activate_step(clead, next_step, now=now)
        return

    clead.current_step = None
    clead.next_execution_time = None
    clead.sending_claimed_at = None
    clead.sending_claim_token = None
    clead.status = 'FINISHED'
    clead.finished_at = timezone.now()
    clead.save(
        update_fields=[
            'current_step',
            'next_execution_time',
            'sending_claimed_at',
            'sending_claim_token',
            'status',
            'finished_at',
        ]
    )
    _maybe_mark_campaign_completed(clead.campaign)


def _execute_non_email_step(clead, step, now=None):
    if step.channel_type == 'CONDITION_REPLY':
        _execute_condition_reply_step(clead, step, now=now)
        return
    if step.channel_type == 'CONDITION_OPEN':
        _execute_condition_open_step(clead, step, now=now)
        return
    if step.channel_type == 'CONDITION_CLICK':
        _execute_condition_click_step(clead, step, now=now)
        return
    logger.info(f"Auto-advancing non-email step {step.channel_type} for {clead.lead.email}")
    _advance_to_next_step(clead, step, now=now)


def _detect_reply_for_campaign_lead(clead, *, with_text=False):
    def result(found, text=None):
        return (found, text) if with_text else found

    if clead.last_replied_at:
        return result(True)
    if clead.status == "REPLIED":
        return result(True)

    message_ids = clead.message_ids()
    if not message_ids:
        return result(False)

    account = clead.campaign.connected_account
    # Reply lookup reads Gmail threads; custom SMTP/IMAP mailboxes rely on the webhook.
    if not account or account.provider != 'GOOGLE':
        return result(False)

    try:
        replies = check_for_replies(account, message_ids, include_identity=True)
    except Exception as err:
        logger.warning(f"Reply lookup failed for {clead.lead.email}: {err}")
        return result(False)

    matched = next((mid for mid in reversed(message_ids) if mid in replies), None)
    if matched is None:
        return result(False)
    reply_id, reply_text = _gmail_reply_identity(replies[matched])
    if getattr(django_settings, 'ENABLE_AUTO_REPLY_DETECTION', False):
        _claim_gmail_reply(clead.pk, reply_id, reply_text, timezone.now(), enqueue_only=True)
    return result(True, reply_text)


def _execute_condition_event_step(clead, step, event_detected, now=None):
    now = now or timezone.now()
    raw_steps = _get_campaign_raw_steps(clead.campaign)
    yes_branch_step_order = _find_branch_step_order(raw_steps, step.step_order, 'yes')
    no_branch_step_order = _find_branch_step_order(raw_steps, step.step_order, 'no')

    if event_detected:
        if yes_branch_step_order and yes_branch_step_order > step.step_order:
            steps = _get_campaign_steps(clead.campaign)
            yes_step = next((s for s in steps if s.step_order == yes_branch_step_order), None)
            if yes_step:
                _activate_step(clead, yes_step, now=now)
                return
        _advance_to_next_step(clead, step, now=now)
        return

    if clead.next_execution_time and clead.next_execution_time > now:
        logger.info(
            f"{step.channel_type} condition still waiting for {clead.lead.email}; "
            f"next check at {clead.next_execution_time}."
        )
        return

    if no_branch_step_order and no_branch_step_order > step.step_order:
        steps = _get_campaign_steps(clead.campaign)
        no_step = next((s for s in steps if s.step_order == no_branch_step_order), None)
        if no_step:
            _activate_step(clead, no_step, now=now)
            return
    # If there is no explicit "no" branch, end the sequence for this lead.
    clead.current_step = None
    clead.next_execution_time = None
    clead.status = 'FINISHED'
    clead.finished_at = timezone.now()
    clead.save(update_fields=['current_step', 'next_execution_time', 'status', 'finished_at'])
    _maybe_mark_campaign_completed(clead.campaign)
    return


def _execute_condition_open_step(clead, step, now=None):
    event_detected = clead.last_opened_at is not None
    _execute_condition_event_step(clead, step, event_detected, now=now)


def _execute_condition_click_step(clead, step, now=None):
    event_detected = clead.last_clicked_at is not None
    _execute_condition_event_step(clead, step, event_detected, now=now)


_OOO_FALLBACK_KEYWORDS = (
    'out of office', 'out of the office', 'out-of-office', 'automatic reply',
    'auto-reply', 'autoreply', 'auto reply', 'away from', 'away until',
    'on leave', 'on vacation', 'on holiday', 'annual leave',
)


def _is_out_of_office_reply(reply_text, clead):
    """
    Classify a directly detected reply. The keyword fallback used when AI is
    unavailable cannot return OUT_OF_OFFICE, so also check common OOO phrases.
    """
    category = analyze_reply(
        reply_text, getattr(clead, 'organization', None), fallback_on_unavailable=True,
    ).get('category')
    if category == 'OUT_OF_OFFICE':
        return True
    text = (reply_text or '').lower()
    return any(keyword in text for keyword in _OOO_FALLBACK_KEYWORDS)


def _execute_condition_reply_step(clead, step, now=None):
    """
    CONDITION_REPLY behavior:
    - Route detected replies through an explicit yes-branch when one exists.
    - Otherwise, stop or continue according to the campaign's stop_on_reply setting.
    - When no reply is detected, follow the configured no-reply path after its wait window.
    """
    now = now or timezone.now()
    raw_steps = _get_campaign_raw_steps(clead.campaign)
    yes_branch_step_order = _find_branch_step_order(raw_steps, step.step_order, 'yes')
    no_branch_step_order = _find_branch_step_order(raw_steps, step.step_order, 'no')

    detected = _detect_reply_for_campaign_lead(clead, with_text=True)
    # Callers that patch the lookup may still return a plain bool.
    has_reply, reply_text = detected if isinstance(detected, tuple) else (bool(detected), None)
    if has_reply and not clead.last_replied_at:
        clead.last_replied_at = now
        update_fields = ['last_replied_at']
        # Only a reply that is not an out-of-office message counts as human
        # evidence. When no message text was fetched (reply_text is None) the
        # reply is left for the classified reply paths.
        if reply_text is not None and not _is_out_of_office_reply(reply_text, clead):
            clead.last_human_reply_at = now
            update_fields.append('last_human_reply_at')
        clead.save(update_fields=update_fields)

    logger.info(
        f"Reply condition evaluated for {clead.lead.email} | status={clead.status} | result={has_reply}"
    )

    if has_reply:
        if yes_branch_step_order and yes_branch_step_order > step.step_order:
            steps = _get_campaign_steps(clead.campaign)
            yes_step = next((s for s in steps if s.step_order == yes_branch_step_order), None)
            
            if yes_step:
                _activate_step(clead, yes_step, now=now)
                logger.info(
                    f"Reply condition matched for {clead.lead.email}; "
                    f"routing to Yes branch step {yes_step.step_order}."
                )
                return

            # Sequence settings indicate a Yes branch, but SequenceStep rows may
            # still be out of sync after a campaign edit. Keep the lead active
            # and retry instead of terminating as REPLIED.
            clead.status = 'ACTIVE'
            clead.next_execution_time = now + timedelta(minutes=5)
            clead.save(update_fields=['status', 'next_execution_time'])
            logger.warning(
                f"Reply condition matched for {clead.lead.email} but step order "
                f"{yes_branch_step_order} was not found; retrying soon."
            )
            return

        if _campaign_stops_on_reply(clead.campaign):
            clead.status = "REPLIED"
            clead.current_step = None
            clead.next_execution_time = None
            clead.save(update_fields=['status', 'current_step', 'next_execution_time'])
            logger.info(f"Reply condition matched for {clead.lead.email}; sequence stopped.")
            _maybe_mark_campaign_completed(clead.campaign)
        else:
            _advance_after_reply_without_yes_branch(clead, step, now=now)
            logger.info(
                f"Reply condition matched for {clead.lead.email}; "
                "continuing because stop_on_reply is disabled."
            )
        return

    # Respect the configured condition window (step.delay_minutes).
    # Before the window expires, keep waiting on this step.
    if clead.next_execution_time and clead.next_execution_time > now:
        logger.info(
            f"Reply condition still waiting for {clead.lead.email}; "
            f"next check at {clead.next_execution_time}."
        )
        return

    # Condition window expired — route to "no" branch or finish.
    logger.info(f"Reply window expired for {clead.lead.email}")
    if no_branch_step_order and no_branch_step_order > step.step_order:
        steps = _get_campaign_steps(clead.campaign)
        no_step = next((s for s in steps if s.step_order == no_branch_step_order), None)
        
        if no_step:
            _activate_step(clead, no_step, now=now)
            logger.info(
                f"Reply condition not met for {clead.lead.email}; "
                f"routing to No branch step {no_step.step_order}."
            )
            return
    clead.current_step = None
    clead.next_execution_time = None
    clead.status = 'FINISHED'
    clead.finished_at = timezone.now()
    clead.save(update_fields=['current_step', 'next_execution_time', 'status', 'finished_at'])
    _maybe_mark_campaign_completed(clead.campaign)
    return


def _handle_detected_campaign_reply(clead, now=None, reply_text='', classification=None):
    """
    Persist a detected reply and apply the campaign stop/branching policy.

    A CONDITION_REPLY yes-branch takes precedence over stop_on_reply. Without
    a yes-branch, disabling stop_on_reply leaves ordinary sequence scheduling
    untouched.
    """
    now = now or timezone.now()
    first_detected_reply = clead.last_replied_at is None
    clead.last_replied_at = now
    update_fields = ['last_replied_at']

    if classification is None:
        classification = analyze_reply(
            reply_text, getattr(clead, 'organization', None), fallback_on_unavailable=True,
        )
    # A scheduler may have stopped the enrollment while classification ran.
    # Persist the reply and opt-out without restarting the sequence.
    if clead.status == 'REPLIED':
        category = classification.get('category')
        if category != 'OUT_OF_OFFICE':
            if reply_text:
                clead.reply_classification = category if category in VALID_REPLY_CLASSIFICATIONS else _fallback_classify_reply(reply_text)
                update_fields.append('reply_classification')
            clead.last_human_reply_at = now
            update_fields.append('last_human_reply_at')
        if reply_text and category != 'OUT_OF_OFFICE':
            if clead.reply_classification == 'UNSUBSCRIBE' and not clead.lead.global_unsubscribe:
                clead.lead.global_unsubscribe = True
                clead.lead.save(update_fields=['global_unsubscribe'])
        clead.save(update_fields=update_fields)
        return

    if classification.get('category') == 'OUT_OF_OFFICE':
        resume_at = now + timedelta(days=7)
        clead.status = 'PAUSED'
        clead.next_execution_time = resume_at
        clead.ooo_resume_at = resume_at
        # Never clear last_human_reply_at here: an earlier human reply stays counted.
        clead.save(update_fields=['last_replied_at', 'status', 'next_execution_time', 'ooo_resume_at'])
        if first_detected_reply:
            transaction.on_commit(
                lambda: _queue_outgoing_webhook(clead, 'lead.replied', now=now)
            )
        resume_ooo_paused_lead.apply_async(
            args=(str(clead.pk), resume_at.isoformat()),
            eta=resume_at,
        )
        logger.info("Paused OOO lead %s until %s", clead.pk, resume_at.isoformat())
        return

    if reply_text:
        category = classification.get('category')
        reply_label = category if category in VALID_REPLY_CLASSIFICATIONS else _fallback_classify_reply(reply_text)
        clead.reply_classification = reply_label
        update_fields.append('reply_classification')
        if reply_label == 'UNSUBSCRIBE' and not clead.lead.global_unsubscribe:
            clead.lead.global_unsubscribe = True
            clead.lead.save(update_fields=['global_unsubscribe'])

    def queue_first_reply_event():
        if first_detected_reply:
            transaction.on_commit(
                lambda: _queue_outgoing_webhook(clead, 'lead.replied', now=now)
            )

    # Reaching here means the reply was not classified as OUT_OF_OFFICE.
    clead.last_human_reply_at = now
    update_fields.append('last_human_reply_at')

    has_reply_yes_branch = _campaign_has_condition_reply_yes_branch(clead.campaign)

    if clead.current_step and clead.current_step.channel_type == 'CONDITION_REPLY':
        clead.save(update_fields=update_fields)
        queue_first_reply_event()
        _execute_condition_reply_step(clead, clead.current_step, now=now)
        return

    if has_reply_yes_branch:
        clead.save(update_fields=update_fields)
        queue_first_reply_event()

        # Recover leads that were closed before the reply was detected.
        if clead.status in {'FINISHED', 'REPLIED'}:
            condition_step = (
                SequenceStep.objects.all_tenants().filter(
                    campaign=clead.campaign,
                    channel_type='CONDITION_REPLY',
                )
                .order_by('step_order')
                .first()
            )
            if condition_step:
                clead.current_step = condition_step
                clead.status = 'ACTIVE'
                clead.next_execution_time = now
                clead.save(update_fields=['current_step', 'status', 'next_execution_time'])
                _execute_condition_reply_step(clead, condition_step, now=now)
        return

    if _campaign_stops_on_reply(clead.campaign):
        clead.status = 'REPLIED'
        clead.current_step = None
        clead.next_execution_time = None
        update_fields.extend(['status', 'current_step', 'next_execution_time'])
        clead.save(update_fields=update_fields)
        queue_first_reply_event()
        _maybe_mark_campaign_completed(clead.campaign)
        return

    # Keep an enrolled lead eligible for the active sequence. For an already
    # active lead, do not disturb its current step or scheduled execution time.
    if clead.status == 'ENROLLED':
        clead.status = 'ACTIVE'
        update_fields.append('status')
    clead.save(update_fields=update_fields)
    queue_first_reply_event()


def _domain_lookup_candidates(domain):
    parts = normalize_domain(domain).split('.')
    if len(parts) < 2:
        return []
    return ['.'.join(parts[index:]) for index in range(len(parts) - 1)]


def _lead_domain_is_blocked(lead):
    email = lead.email or ''
    if '@' not in email:
        return False

    candidates = _domain_lookup_candidates(email.rsplit('@', 1)[-1])
    if not candidates:
        return False

    from django.db.models.functions import Lower

    return BlockedDomain.objects.all_tenants().filter(
        organization_id=lead.organization_id,
    ).annotate(normalized_domain=Lower('domain')).filter(
        normalized_domain__in=candidates,
    ).exists()


def _skip_blocked_domain_lead(clead):
    if not _lead_domain_is_blocked(clead.lead):
        return False

    clead.status = 'SKIPPED'
    clead.current_step = None
    clead.next_execution_time = None
    clead.save(update_fields=['status', 'current_step', 'next_execution_time'])
    logger.info(f"Skipping email send for blocked domain lead {clead.lead.email}.")
    _maybe_mark_campaign_completed(clead.campaign)
    return True


def _mark_matching_account_leads_bounced(account, failed_recipients, now=None):
    now = now or timezone.now()
    normalized_recipients = {
        str(recipient or '').strip().lower()
        for recipient in failed_recipients
        if str(recipient or '').strip()
    }
    if not normalized_recipients:
        return 0

    email_query = Q()
    for recipient in normalized_recipients:
        email_query |= Q(lead__email__iexact=recipient)

    bounced = 0
    matching_leads = CampaignLead.objects.all_tenants().filter(
        email_query,
        campaign__connected_account=account,
        status__in=['ACTIVE', 'ENROLLED', 'FINISHED'],
    ).select_related('campaign', 'lead')

    for clead in matching_leads:
        if _mark_campaign_lead_bounced(clead, now=now):
            bounced += 1

    return bounced


def _campaign_tracking_enabled(campaign, setting_name):
    """Return whether a campaign tracking setting is enabled (default: enabled)."""
    settings = campaign.settings if isinstance(campaign.settings, dict) else {}
    return bool(settings.get(setting_name, True))


def _resolve_tracking_base_url(organization=None):
    if (
        organization is not None
        and getattr(organization, 'custom_tracking_domain', None)
        and getattr(organization, 'custom_tracking_domain_verified', False)
    ):
        return f"https://{organization.custom_tracking_domain}"
    return getattr(django_settings, 'BACKEND_BASE_URL', 'http://127.0.0.1:8000').rstrip('/')


def inject_open_tracking_pixel(html_body, campaign_lead_id, step_id, organization=None):
    """Inject a 1x1 invisible open-tracking pixel into an HTML email body."""
    if not html_body:
        return html_body

    base_url = _resolve_tracking_base_url(organization=organization)
    query = urllib.parse.urlencode({'t': generate_open_token(campaign_lead_id, step_id)})
    pixel_url = f"{base_url}/api/v1/opens/track/?{query}"
    pixel_tag = (
        f'<img src="{pixel_url}" alt="" width="1" height="1" '
        'style="display:none;width:1px;height:1px;border:0;" />'
    )
    if '</body>' in html_body.lower():
        idx = html_body.lower().rfind('</body>')
        return html_body[:idx] + pixel_tag + html_body[idx:]
    return html_body + pixel_tag


def rewrite_email_links(html_body, campaign_lead_id, step_id, organization=None):
    """
    Parses the email body, finds all anchor tags, and replaces the href
    with our tracking redirect URL.
    """
    if not html_body:
        return html_body

    soup = BeautifulSoup(html_body, 'html.parser')
    if (
        organization is not None
        and getattr(organization, 'custom_tracking_domain', None)
        and getattr(organization, 'custom_tracking_domain_verified', False)
    ):
        base_url = f"https://{organization.custom_tracking_domain}"
    else:
        base_url = getattr(django_settings, 'BACKEND_BASE_URL', 'http://127.0.0.1:8000').rstrip('/')
    tracking_endpoint = f"{base_url}/api/v1/clicks/track/"

    for a_tag in soup.find_all('a', href=True):
        original_url = a_tag.get('href', '').strip()

        # mailto:, tel:, in-page anchors and already-tracked links are left alone.
        if urllib.parse.urlsplit(original_url).scheme.lower() not in TRACKABLE_LINK_SCHEMES:
            continue
        if tracking_endpoint in original_url:
            continue

        # The token is bound to this destination, so the endpoint can't be used as an open redirect.
        query = urllib.parse.urlencode({
            't': generate_click_token(campaign_lead_id, step_id, original_url),
            'dest': original_url,
        })
        a_tag['href'] = f"{tracking_endpoint}?{query}"

    return str(soup)


def _check_org_email_rate_limit(organization_id, campaign_id=None):
    """
    Enforce a per-organization sliding/fixed-window email rate limit using Django's cache (Redis).
    Returns True if the send is within quota, False if throttled.
    """
    limit = int(getattr(django_settings, 'ORG_EMAIL_RATE_LIMIT', 60))
    window = int(getattr(django_settings, 'ORG_EMAIL_RATE_WINDOW_SECONDS', 60))
    if limit <= 0 or window <= 0:
        return True

    scope_id = organization_id if organization_id is not None else f"campaign:{campaign_id}"
    key = f"email_rate_limit:org:{scope_id}"
    try:
        return increment_window_counter(key, window) <= limit
    except RedisError:
        logger.warning("Redis unavailable for email rate limit on %s", scope_id)
        return False


@shared_task
def update_warmup_limits():
    """Apply the limit for the current UTC calendar day to each warming mailbox."""
    today = timezone.now().date()
    final_day = len(MAILBOX_WARMUP_LIMITS) + 1
    warming = ConnectedEmailAccount.objects.all_tenants().filter(
        warmup_enabled=True, warmup_start_date__lte=today,
    )
    updated = 0
    for account in warming.select_related('organization').iterator():
        day = min((today - account.warmup_start_date).days + 1, final_day)
        ceiling = account.organization.global_daily_send_limit
        limit = min(MAILBOX_WARMUP_LIMITS[day - 1], ceiling) if day < final_day else ceiling
        if (day, limit) == (account.warmup_day, account.daily_send_limit) and limit < ceiling:
            continue
        # A concurrent task may already have applied this day or a later day.
        updated += warming.filter(
            pk=account.pk,
            warmup_start_date=account.warmup_start_date,
            warmup_day=account.warmup_day,
            daily_send_limit=account.daily_send_limit,
            warmup_day__lte=day,
        ).update(warmup_day=day, daily_send_limit=limit, warmup_enabled=limit < ceiling)
    return updated


def _reserve_daily_send(organization, today=None):
    """
    Take one email from the organization's budget for today (all campaigns combined).

    Returns True when the send may go ahead and False once the daily limit is reached.
    The conditional UPDATE is atomic, so two workers can never both take the last slot.
    """
    today = today or timezone.now().date()
    DailySendCount.objects.all_tenants().get_or_create(organization=organization, date=today)
    taken = DailySendCount.objects.all_tenants().filter(
        organization=organization,
        date=today,
        count__lt=organization.global_daily_send_limit,
    ).update(count=F('count') + 1)
    return taken == 1


def _release_daily_send(organization, today):
    """Give back a slot taken by _reserve_daily_send when the email was not actually sent."""
    DailySendCount.objects.all_tenants().filter(
        organization=organization,
        date=today,
        count__gt=0,
    ).update(count=F('count') - 1)


def _get_campaign_daily_limit(campaign):
    """Return the validated positive per-campaign daily send limit, or None if unset."""
    if campaign is None or not isinstance(campaign.settings, dict):
        return None
    raw = campaign.settings.get('daily_limit')
    if raw is None or isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if raw > 0 else None


def _reserve_campaign_send(organization, account, today, campaign=None):
    campaign_limit = _get_campaign_daily_limit(campaign)
    has_mailbox_limit = account is not None and account.daily_send_limit is not None
    if not has_mailbox_limit and campaign is None:
        return _reserve_daily_send(organization, today)

    with transaction.atomic():
        if not _reserve_daily_send(organization, today):
            return False
        if has_mailbox_limit:
            usage, _ = MailboxDailySendCount.objects.get_or_create(mailbox=account, date=today)
            if not MailboxDailySendCount.objects.filter(
                pk=usage.pk, count__lt=account.daily_send_limit,
            ).update(count=F('count') + 1):
                transaction.set_rollback(True)
                return False
        if campaign is not None:
            # Always track per-campaign usage so tightening daily_limit later today still enforces prior sends.
            campaign_usage, _ = CampaignDailySendCount.objects.get_or_create(campaign=campaign, date=today)
            campaign_qs = CampaignDailySendCount.objects.filter(pk=campaign_usage.pk)
            if campaign_limit is not None:
                campaign_qs = campaign_qs.filter(count__lt=campaign_limit)
            if not campaign_qs.update(count=F('count') + 1):
                transaction.set_rollback(True)
                return False
        return True


def _release_campaign_send(organization, account, today, campaign=None):
    with transaction.atomic():
        _release_daily_send(organization, today)
        if account is not None and account.daily_send_limit is not None:
            MailboxDailySendCount.objects.filter(
                mailbox=account, date=today, count__gt=0,
            ).update(count=F('count') - 1)
        if campaign is not None:
            CampaignDailySendCount.objects.filter(
                campaign=campaign, date=today, count__gt=0,
            ).update(count=F('count') - 1)


SEND_CLAIM_LEASE_SECONDS = 5 * 60


def _get_send_claim_lease_seconds():
    raw = getattr(django_settings, 'CAMPAIGN_SEND_CLAIM_LEASE_SECONDS', SEND_CLAIM_LEASE_SECONDS)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return SEND_CLAIM_LEASE_SECONDS
    return max(value, 1)


def _send_claim_expiry_cutoff(now=None):
    now = now or timezone.now()
    return now - timedelta(seconds=_get_send_claim_lease_seconds())


def _has_active_send_claim(clead, now=None):
    if not clead.sending_claimed_at:
        return False
    return clead.sending_claimed_at > _send_claim_expiry_cutoff(now)


def _queued_claim_token_for_step(step_id):
    return f"queued:{step_id}"


def _new_execution_claim_token():
    return f"run:{uuid.uuid4().hex}"


def _claim_campaign_lead_for_dispatch(campaign_lead_id, step_id, *, now=None):
    """Atomically claim a CampaignLead for queued dispatch using a stable per-step token.

    Using a stable ``queued:<step_id>`` token allows lease recovery under high
    queue latency to refresh the lease without invalidating already-queued work
    that is closest to executing.
    """
    now = now or timezone.now()
    stale_cutoff = _send_claim_expiry_cutoff(now)
    dispatch_token = _queued_claim_token_for_step(step_id)
    updated = (
        CampaignLead.objects.all_tenants()
        .filter(
            id=campaign_lead_id,
            current_step_id=step_id,
            status__in=['ENROLLED', 'ACTIVE'],
            next_execution_time__isnull=False,
            next_execution_time__lte=now,
        )
        .filter(Q(sending_claimed_at__isnull=True) | Q(sending_claimed_at__lte=stale_cutoff))
        .filter(Exists(Campaign.objects.all_tenants().filter(pk=OuterRef('campaign_id'), status='ACTIVE')))
        .update(sending_claimed_at=now, sending_claim_token=dispatch_token)
    )
    return dispatch_token if updated else None


def _claim_campaign_lead_for_send(
    campaign_lead_id,
    step_id,
    *,
    now=None,
    is_manual=False,
    expected_token=None,
):
    """Atomically acquire a single-use running execution lease on a CampaignLead.

    When ``expected_token`` is provided (e.g. a ``queued:<step_id>`` dispatch
    token), atomically consumes it by rotating ``sending_claim_token`` to a
    fresh ``run:<uuid>`` execution token so duplicate deliveries cannot both
    proceed. Otherwise acquires a fresh ``run:<uuid>`` lease only when
    unclaimed or when the previous lease has expired.
    """
    now = now or timezone.now()
    claim_filters = {
        'id': campaign_lead_id,
        'current_step_id': step_id,
        'status__in': ['ENROLLED', 'ACTIVE'],
        'next_execution_time__isnull': False,
    }
    if not is_manual:
        claim_filters['next_execution_time__lte'] = now

    qs = CampaignLead.objects.all_tenants().filter(**claim_filters).filter(
        Exists(Campaign.objects.all_tenants().filter(pk=OuterRef('campaign_id'), status='ACTIVE'))
    )
    if expected_token is not None:
        qs = qs.filter(sending_claim_token=expected_token)
    else:
        stale_cutoff = _send_claim_expiry_cutoff(now)
        qs = qs.filter(Q(sending_claimed_at__isnull=True) | Q(sending_claimed_at__lte=stale_cutoff))

    execution_token = _new_execution_claim_token()
    updated = qs.update(sending_claimed_at=now, sending_claim_token=execution_token)
    return execution_token if updated else None


def _refresh_send_claim(campaign_lead_id, claim_token, *, step_id=None, now=None):
    """Verify the worker still owns ``claim_token`` and refresh its lease timestamp."""
    if not claim_token:
        return False
    now = now or timezone.now()
    filters = {
        'id': campaign_lead_id,
        'sending_claim_token': claim_token,
        'status__in': ['ENROLLED', 'ACTIVE'],
    }
    if step_id is not None:
        filters['current_step_id'] = step_id
    updated = (
        CampaignLead.objects.all_tenants()
        .filter(**filters)
        .filter(Exists(Campaign.objects.all_tenants().filter(pk=OuterRef('campaign_id'), status='ACTIVE')))
        .update(sending_claimed_at=now)
    )
    return bool(updated)


def _release_send_claim(campaign_lead_id, claim_token, *, expected_claimed_at=None, **extra_updates):
    """Release an in-flight send lease only if the row still holds ``claim_token``."""
    if not claim_token:
        return 0
    updates = {
        'sending_claimed_at': None,
        'sending_claim_token': None,
        **extra_updates,
    }
    filters = {
        'id': campaign_lead_id,
        'sending_claim_token': claim_token,
    }
    if expected_claimed_at is not None:
        filters['sending_claimed_at'] = expected_claimed_at
    return CampaignLead.objects.all_tenants().filter(**filters).update(**updates)


def _start_of_next_day(now=None):
    now = now or timezone.now()
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


@shared_task(bind=True, max_retries=5)
def send_email_step(self, campaign_lead_id, step_id, is_manual=False, priority=None, claim_token=None):
    """
    Dispatch an email through the selected connected account or fall back to mock logging.
    """
    active_claim_token = None
    keep_claim_for_retry = False
    provider_accepted = False
    try:
        clead = CampaignLead.objects.all_tenants().select_related('lead', 'campaign__connected_account').get(id=campaign_lead_id)
        step = SequenceStep.objects.all_tenants().get(id=step_id)
        now = timezone.now()

        if (
            clead.campaign.status != 'ACTIVE'
            or clead.status not in ('ENROLLED', 'ACTIVE')
            or clead.current_step_id != step.id
            or (not is_manual and (clead.next_execution_time is None or clead.next_execution_time > now))
        ):
            logger.info(
                f"Skipping email step for {clead.lead.email} on step {step.step_order} "
                f"(campaign_status={clead.campaign.status}, lead_status={clead.status}, "
                f"current_step_id={clead.current_step_id}, expected_step_id={step.id}, "
                f"next_execution_time={clead.next_execution_time})."
            )
            return

        if claim_token is not None:
            if clead.sending_claim_token != claim_token:
                logger.info(
                    f"Skipping stale send claim for {clead.lead.email} on step {step.step_order}"
                )
                return
            active_claim_token = claim_token
        elif _has_active_send_claim(clead, now):
            logger.info(
                f"Skipping send for {clead.lead.email} on step {step.step_order}; "
                f"an active sending lease is already held."
            )
            return

        if clead.lead.global_unsubscribe:
            logger.info(
                f"Skipping email send for unsubscribed lead {clead.lead.email}."
            )
            clead.status = 'FINISHED'
            clead.finished_at = timezone.now()
            clead.current_step = None
            clead.next_execution_time = None
            clead.sending_claimed_at = None
            clead.sending_claim_token = None
            clead.save(
                update_fields=[
                    'status',
                    'finished_at',
                    'current_step',
                    'next_execution_time',
                    'sending_claimed_at',
                    'sending_claim_token',
                ]
            )
            active_claim_token = None
            _maybe_mark_campaign_completed(clead.campaign)
            return

        if step.channel_type != 'EMAIL':
            if active_claim_token:
                _release_send_claim(clead.id, active_claim_token)
                active_claim_token = None
            _execute_non_email_step(clead, step)
            return

        if _skip_blocked_domain_lead(clead):
            if active_claim_token:
                _release_send_claim(clead.id, active_claim_token)
                active_claim_token = None
            return

        if not _check_org_email_rate_limit(clead.campaign.organization_id, clead.campaign_id):
            logger.warning(
                f"Rate limit blocked send for organization {clead.campaign.organization_id}; "
                f"deferring email to {clead.lead.email}"
            )
            if not getattr(django_settings, 'CELERY_TASK_ALWAYS_EAGER', False):
                window = int(getattr(django_settings, 'ORG_EMAIL_RATE_WINDOW_SECONDS', 60))
                target_queue = 'fast' if (is_manual or priority == 'fast') else 'bulk'
                if active_claim_token:
                    keep_claim_for_retry = True
                raise self.retry(countdown=min(window, 10), queue=target_queue)
            return

        # Atomic guard: consume any dispatch token (rotating to a single-use
        # run:<uuid> execution token) or acquire a fresh execution lease
        # without nullifying next_execution_time.
        claimed_token = _claim_campaign_lead_for_send(
            campaign_lead_id,
            step_id,
            now=now,
            is_manual=is_manual,
            expected_token=claim_token,
        )
        if not claimed_token:
            logger.info(
                f"Skipping duplicate or ineligible send for {clead.lead.email} on step {step.step_order}"
            )
            active_claim_token = None
            return
        active_claim_token = claimed_token

        organization = clead.campaign.organization
        account = clead.campaign.connected_account
        quota_now = timezone.now()
        if not _reserve_campaign_send(organization, account, quota_now.date(), campaign=clead.campaign):
            _release_send_claim(
                clead.id,
                active_claim_token,
                next_execution_time=_start_of_next_day(quota_now),
            )
            active_claim_token = None
            logger.info(
                f"Organization, mailbox, or campaign daily send limit reached; "
                f"deferring {clead.lead.email} to tomorrow."
            )
            return

        try:
            subject, body = personalize_email(step.template_subject, step.template_body, clead.lead)
            # Always convert builder text to HTML; tracking is an independent campaign setting.
            body = plain_text_to_html(body)
            if _campaign_tracking_enabled(clead.campaign, 'track_clicks'):
                body = rewrite_email_links(body, campaign_lead_id, step_id, organization=clead.organization)
            if _campaign_tracking_enabled(clead.campaign, 'track_opens'):
                body = inject_open_tracking_pixel(body, campaign_lead_id, step_id, organization=clead.organization)

            # Re-verify and extend lease right before calling the external provider
            # so a worker whose lease expired during slow AI personalization never
            # sends after another worker has taken over.
            if not _refresh_send_claim(clead.id, active_claim_token, step_id=step.id):
                logger.warning(
                    f"Lost sending lease before provider dispatch for {clead.lead.email} "
                    f"on step {step.step_order}; aborting duplicate send."
                )
                _release_campaign_send(organization, account, quota_now.date(), campaign=clead.campaign)
                return

            if account:
                history = clead.message_ids()
                if account.provider == 'GOOGLE':
                    # Gmail requires matching subjects as well as threadId and MIME headers.
                    if clead.gmail_thread_id:
                        subject = clead.gmail_thread_subject or subject
                    result = send_gmail(
                        account,
                        clead.lead.email,
                        subject,
                        body,
                        unsubscribe_url=build_unsubscribe_url(clead.lead),
                        thread_id=clead.gmail_thread_id or None,
                        references=clead.gmail_references,
                        return_metadata=True,
                    )
                    provider_accepted = True
                    # Older adapters and existing test doubles return only the API ID.
                    if isinstance(result, dict):
                        message_id = result['id']
                        clead.gmail_thread_id = result.get('threadId') or clead.gmail_thread_id
                        clead.gmail_thread_subject = subject or ''
                        if result.get('rfc_id'):
                            clead.gmail_references = [*clead.gmail_references, result['rfc_id']]
                    else:
                        message_id = result
                    logger.info(f"Gmail SENT to {clead.lead.email} | msg_id={message_id}")
                elif account.provider in ('CUSTOM', 'SMTP'):
                    message_id = send_smtp_email(
                        account,
                        clead.lead.email,
                        subject,
                        body,
                        unsubscribe_url=build_unsubscribe_url(clead.lead),
                        references=history,
                    )
                    provider_accepted = True
                    logger.info(f"SMTP SENT to {clead.lead.email} | msg_id={message_id}")
                else:
                    raise RuntimeError(f"Unsupported email provider: {account.provider}")
            else:
                provider_accepted = True
                logger.info(f"Mock SENDING EMAIL to {clead.lead.email} | Subject: {subject}")
        except Exception as send_err:
            logger.error(f"Email send failed for {clead.lead.email}: {send_err}")
            _release_campaign_send(organization, account, quota_now.date(), campaign=clead.campaign)
            _release_send_claim(
                clead.id,
                active_claim_token,
                next_execution_time=timezone.now() + timedelta(minutes=15),
            )
            active_claim_token = None
            return

        # Conditional finalization: only mutate lead state and advance step if
        # this worker still owns the execution token, preventing an expired
        # worker from clearing a replacement worker's claim.
        if not CampaignLead.objects.all_tenants().filter(
            pk=clead.id,
            sending_claim_token=active_claim_token,
        ).exists():
            logger.warning(
                f"Skipping post-send finalization for {clead.lead.email} on step {step.step_order}; "
                f"sending lease was taken over."
            )
            active_claim_token = None
            return

        if account:
            clead.sent_message_ids = list(dict.fromkeys([*history, message_id]))
            clead.last_sent_message_id = message_id
            clead.save(update_fields=[
                'last_sent_message_id', 'sent_message_ids', 'gmail_thread_id',
                'gmail_thread_subject', 'gmail_references',
            ])

        Campaign.objects.all_tenants().filter(id=clead.campaign_id).update(last_sent_at=timezone.now())

        _advance_to_next_step(clead, step)
        active_claim_token = None

    except Exception as e:
        if keep_claim_for_retry:
            raise
        logger.error(f"Failed to send email step: {e}")
    finally:
        # Never release the claim if the provider already accepted the email
        # and a post-send DB write failed; doing so would cause the next
        # scheduler tick to resend the same step immediately.
        if active_claim_token and not keep_claim_for_retry and not provider_accepted:
            _release_send_claim(campaign_lead_id, active_claim_token)


@shared_task
def process_active_leads():
    """
    Runs every minute via Celery Beat to fetch scheduled tasks and execute them.
    """
    processed = process_active_leads_once()
    return f"Triggered execution for {processed} campaign leads."


def process_active_leads_once(now=None, time_budget_seconds=None, campaign_id=None):
    """
    Process currently due campaign leads exactly once.
    Returns the number of leads that were advanced/queued.

    With a time budget, no new lead is started once it is spent; the rest are
    picked up by the next pass.
    """
    now = now or timezone.now()
    stale_cutoff = _send_claim_expiry_cutoff(now)
    deadline = time.monotonic() + time_budget_seconds if time_budget_seconds else None

    ready_leads = CampaignLead.objects.all_tenants().filter(
        Q(next_execution_time__isnull=True) | Q(next_execution_time__lte=now),
        Q(sending_claimed_at__isnull=True) | Q(sending_claimed_at__lte=stale_cutoff),
        status__in=['ENROLLED', 'ACTIVE'],
        campaign__status='ACTIVE',
    ).select_related('campaign', 'current_step', 'lead').order_by('next_execution_time', 'created_at')
    if campaign_id is not None:
        ready_leads = ready_leads.filter(campaign_id=campaign_id)

    processed = 0
    eager_mode = bool(getattr(django_settings, 'CELERY_TASK_ALWAYS_EAGER', False))
    for clead in ready_leads:
        if deadline is not None and time.monotonic() >= deadline:
            logger.info("Scheduler pass hit its %ss time budget; remaining leads run on the next pass.", time_budget_seconds)
            break
        if clead.lead.global_unsubscribe:
            logger.info(
                f"Skipping campaign lead {clead.lead.email} because lead has globally unsubscribed."
            )
            clead.status = 'FINISHED'
            clead.finished_at = timezone.now()
            clead.current_step = None
            clead.next_execution_time = None
            clead.sending_claimed_at = None
            clead.sending_claim_token = None
            clead.save(
                update_fields=[
                    'status',
                    'finished_at',
                    'current_step',
                    'next_execution_time',
                    'sending_claimed_at',
                    'sending_claim_token',
                ]
            )
            _maybe_mark_campaign_completed(clead.campaign)
            processed += 1
            continue

        lead_processed = False
        for _ in range(20):
            if _has_active_send_claim(clead, now):
                break

            if not clead.current_step:
                if clead.status not in {'ENROLLED', 'ACTIVE'}:
                    break
                
                steps = _get_campaign_steps(clead.campaign)
                first_step = steps[0] if steps else None
                
                if not first_step:
                    break
                clead.current_step = first_step
                clead.next_execution_time = now + timedelta(minutes=max(first_step.delay_minutes, 0))
                clead.status = 'ACTIVE'
                clead.save(update_fields=['current_step', 'next_execution_time', 'status'])

            if not clead.next_execution_time:
                clead.next_execution_time = now + timedelta(minutes=max(clead.current_step.delay_minutes, 0))
                clead.save(update_fields=['next_execution_time'])

            if clead.next_execution_time > now:
                break

            if clead.current_step.channel_type == 'EMAIL':
                prev_step_id = clead.current_step_id
                prev_next_time = clead.next_execution_time
                if not eager_mode:
                    claim_token = _claim_campaign_lead_for_dispatch(
                        clead.id,
                        clead.current_step_id,
                        now=now,
                    )
                    if not claim_token:
                        break
                    try:
                        send_email_step.delay(
                            str(clead.id),
                            str(clead.current_step.id),
                            claim_token=claim_token,
                        )
                    except Exception:
                        _release_send_claim(
                            clead.id,
                            claim_token,
                            expected_claimed_at=now,
                        )
                        raise
                    lead_processed = True
                    break

                send_email_step.delay(str(clead.id), str(clead.current_step.id))
                lead_processed = True
                clead.refresh_from_db(
                    fields=[
                        'current_step',
                        'next_execution_time',
                        'status',
                        'sending_claimed_at',
                        'sending_claim_token',
                    ]
                )
                if _has_active_send_claim(clead, now):
                    break
                if clead.current_step_id == prev_step_id and clead.next_execution_time == prev_next_time:
                    # Task likely queued/mocked but not executed inline; avoid repeated dispatch.
                    break
                if clead.next_execution_time and clead.next_execution_time > now:
                    break
                continue

            _execute_non_email_step(clead, clead.current_step, now=now)
            lead_processed = True
            clead.refresh_from_db(
                fields=[
                    'current_step',
                    'next_execution_time',
                    'status',
                    'sending_claimed_at',
                    'sending_claim_token',
                ]
            )

        if lead_processed:
            processed += 1

    return processed


@shared_task
def resume_ooo_paused_lead(campaign_lead_id, expected_resume_at):
    """Resume only the OOO pause created for this exact scheduled timestamp."""
    try:
        clead = CampaignLead.objects.all_tenants().get(pk=campaign_lead_id)
    except CampaignLead.DoesNotExist:
        return {'status': 'skipped', 'reason': 'lead_not_found'}

    if clead.status != 'PAUSED' or not clead.ooo_resume_at:
        return {'status': 'skipped', 'reason': 'not_ooo_paused'}
    if clead.ooo_resume_at.isoformat() != expected_resume_at:
        return {'status': 'skipped', 'reason': 'stale_resume_task'}

    now = timezone.now()
    updated = CampaignLead.objects.all_tenants().filter(
        pk=campaign_lead_id,
        status='PAUSED',
        ooo_resume_at=clead.ooo_resume_at,
    ).update(
        status='ACTIVE',
        next_execution_time=now,
        ooo_resume_at=None,
    )
    if not updated:
        return {'status': 'skipped', 'reason': 'state_changed'}
    from .signals import _update_campaign_counters
    _update_campaign_counters(clead.campaign)
    logger.info("Resumed OOO-paused campaign lead %s", clead.pk)
    return {'status': 'resumed', 'campaign_lead_id': str(clead.pk)}


REPLY_CLAIM_SECONDS = 15 * 60
MAX_PROCESSED_REPLY_IDS = 200


def _gmail_reply_identity(reply):
    if isinstance(reply, dict):
        return reply['id'], reply['text']
    return 'legacy:' + hashlib.sha256(reply.encode()).hexdigest(), reply


def _claim_gmail_reply(lead_id, reply_id=None, reply_text=None, detected_at=None, *, enqueue_only=False):
    """Persist arrivals before leasing the oldest pending reply."""
    with transaction.atomic():
        current = CampaignLead.objects.all_tenants().select_for_update().filter(pk=lead_id).first()
        if current is None:
            return None
        queue = list(current.pending_reply_queue)
        # A fetched reply remains actionable even if enrollment stopped concurrently.
        if reply_id is not None and reply_id not in current.processed_reply_ids:
            if not any(item['id'] == reply_id for item in queue):
                queue.append({'id': reply_id, 'text': reply_text, 'at': detected_at.isoformat()})
        if queue != current.pending_reply_queue:
            current.pending_reply_queue = queue
            current.save(update_fields=['pending_reply_queue'])
        if enqueue_only or not queue:
            return None
        claim = current.reply_processing_claim or {}
        now = timezone.now().timestamp()
        if claim.get('expires_at', 0) > now:
            return None
        token = str(uuid.uuid4())
        item = queue[0]
        current.reply_processing_claim = {
            'token': token, 'reply_id': item['id'], 'expires_at': now + REPLY_CLAIM_SECONDS,
        }
        current.save(update_fields=['reply_processing_claim'])
        return token, current.organization, item


def _release_gmail_reply_claim(lead_id, token):
    with transaction.atomic():
        current = CampaignLead.objects.all_tenants().select_for_update().filter(pk=lead_id).first()
        if current and (current.reply_processing_claim or {}).get('token') == token:
            current.reply_processing_claim = {}
            current.save(update_fields=['reply_processing_claim'])


def _process_gmail_reply(lead_id, reply_id=None, reply_text=None, detected_at=None):
    from django.utils.dateparse import parse_datetime

    claimed = _claim_gmail_reply(lead_id, reply_id, reply_text, detected_at)
    if not claimed:
        return False
    token, organization, item = claimed
    try:
        classification = analyze_reply(item['text'], organization, fallback_on_unavailable=True)
        with transaction.atomic():
            current = CampaignLead.objects.all_tenants().select_for_update().filter(pk=lead_id).first()
            if (current is None or (current.reply_processing_claim or {}).get('token') != token
                    or item['id'] in current.processed_reply_ids):
                return False
            # Other stopped states must never be resumed by a delayed reply.
            if (
                current.status in ['ACTIVE', 'ENROLLED', 'FINISHED', 'REPLIED']
                or (current.status == 'PAUSED' and current.ooo_resume_at is not None)
            ):
                was_ooo_paused = current.status == 'PAUSED' and current.ooo_resume_at is not None
                _handle_detected_campaign_reply(
                    current, now=parse_datetime(item['at']), reply_text=item['text'], classification=classification,
                )
                if was_ooo_paused and current.status != 'PAUSED' and current.ooo_resume_at is not None:
                    current.ooo_resume_at = None
                    current.save(update_fields=['ooo_resume_at'])
            else:
                category = classification.get('category')
                if category in VALID_REPLY_CLASSIFICATIONS:
                    current.reply_classification = category
                    current.last_human_reply_at = parse_datetime(item['at']) or timezone.now()
                    current.save(update_fields=['reply_classification', 'last_human_reply_at'])
                    if category == 'UNSUBSCRIBE' and not current.lead.global_unsubscribe:
                        current.lead.global_unsubscribe = True
                        current.lead.save(update_fields=['global_unsubscribe'])
            current.processed_reply_ids = [*current.processed_reply_ids, item['id']][-MAX_PROCESSED_REPLY_IDS:]
            current.pending_reply_queue = [entry for entry in current.pending_reply_queue if entry['id'] != item['id']]
            current.reply_processing_claim = {}
            current.save(update_fields=['processed_reply_ids', 'pending_reply_queue', 'reply_processing_claim'])
        return True
    finally:
        _release_gmail_reply_claim(lead_id, token)


@shared_task
def poll_gmail_for_replies():
    """
    Runs every 5 minutes via Celery Beat.
    Checks connected Gmail accounts for replies to sent campaign emails.
    """
    if not getattr(django_settings, 'ENABLE_AUTO_REPLY_DETECTION', False):
        return "Reply polling disabled"

    finished_lookback_days = getattr(django_settings, 'FINISHED_REPLY_LOOKBACK_DAYS', 14)
    finished_cutoff = timezone.now() - timedelta(days=finished_lookback_days)

    active_leads = CampaignLead.objects.all_tenants().filter(
        Q(last_sent_message_id__isnull=False) | ~Q(sent_message_ids=[]),
        (
            Q(status__in=['ACTIVE', 'ENROLLED'])
            | Q(status='PAUSED', ooo_resume_at__isnull=False)
            | Q(status='FINISHED', finished_at__gte=finished_cutoff)
        ),
        campaign__connected_account__provider='GOOGLE',
    ).select_related('campaign__connected_account', 'lead')

    account_map = {}
    for clead in active_leads:
        acct = clead.campaign.connected_account
        if acct.id not in account_map:
            account_map[acct.id] = {'account': acct, 'leads': []}
        account_map[acct.id]['leads'].append(clead)

    total_replies = 0
    for data in account_map.values():
        account = data['account']
        leads = data['leads']
        msg_ids = [mid for cl in leads for mid in cl.message_ids()]
        message_thread_ids = {}
        for cl in leads:
            if cl.gmail_thread_id and cl.last_sent_message_id:
                message_thread_ids.setdefault(cl.last_sent_message_id, cl.gmail_thread_id)

        try:
            replies = check_for_replies(
                account,
                msg_ids,
                include_identity=True,
                message_thread_ids=message_thread_ids,
            )
        except Exception as e:
            logger.error(f"Failed to poll replies for {account.email_address}: {e}")
            continue

        for clead in leads:
            # A shared thread can match multiple steps. Handle each lead only once.
            matched = next((mid for mid in reversed(clead.message_ids()) if mid in replies), None)
            if matched is not None:
                detected_at = timezone.now()
                reply = replies[matched]
                if isinstance(reply, dict):
                    reply_id, reply_text = reply['id'], reply['text']
                    # Legacy enrollments have a reply timestamp but no message IDs.
                    # Ignore messages already present when that reply was detected.
                    if clead.last_replied_at and not clead.processed_reply_ids and not clead.pending_reply_queue:
                        try:
                            received = int(reply.get('internal_date') or 0) / 1000
                        except (TypeError, ValueError):
                            received = 0
                        if not received or received <= clead.last_replied_at.timestamp():
                            continue
                else:
                    reply_id, reply_text = _gmail_reply_identity(reply)
                try:
                    processed = _process_gmail_reply(clead.pk, reply_id, reply_text, detected_at)
                except Exception:
                    logger.exception('Failed to process incoming reply for enrollment %s', clead.pk)
                    continue
                if not processed:
                    continue
                total_replies += 1
                logger.info(
                    "Reply detected for %s in campaign %s",
                    clead.lead.email,
                    clead.campaign.name,
                )

    # Retry durable pending replies even if Gmail now returns a newer message.
    pending_ids = CampaignLead.objects.all_tenants().exclude(pending_reply_queue=[]).values_list('pk', flat=True)
    for lead_id in list(pending_ids):
        try:
            _process_gmail_reply(lead_id)
        except Exception:
            logger.exception('Failed to retry pending reply for enrollment %s', lead_id)

    return f"Detected {total_replies} new replies."


@shared_task
def check_imap_bounces():
    """
    Poll connected inboxes for unread bounce notifications and mark matching campaign leads as BOUNCED.
    """
    if not getattr(django_settings, 'ENABLE_AUTO_BOUNCE_DETECTION', True):
        return "Bounce polling disabled"

    # Exists keeps every condition on the same lead. A negated filter across the join
    # would drop accounts that also have a lead with no sent messages.
    sent_leads = CampaignLead.objects.all_tenants().filter(
        Q(last_sent_message_id__isnull=False) | ~Q(sent_message_ids=[]),
        campaign__connected_account=OuterRef('pk'),
        status__in=['ACTIVE', 'ENROLLED', 'FINISHED'],
    )
    accounts = ConnectedEmailAccount.objects.all_tenants().filter(Exists(sent_leads))

    total_bounced = 0
    scanned_messages = 0
    for account in accounts:
        try:
            if account.provider == 'GOOGLE':
                candidates = find_gmail_bounce_candidates(account)
            elif account.provider in ('CUSTOM', 'SMTP') and account.imap_host:
                candidates = find_imap_bounce_candidates(account)
            else:
                logger.info(
                    f"Skipping bounce polling for {account.email_address}: no supported inbox for provider {account.provider}."
                )
                continue
        except Exception as exc:
            logger.error(f"Failed to poll bounces for {account.email_address}: {exc}")
            continue

        for candidate in candidates:
            scanned_messages += 1
            message_id = candidate.get('message_id')
            failed_recipients = candidate.get('failed_recipients') or []

            processed = False
            try:
                if candidate.get('is_test'):
                    # Test messages are never associated with enrolled leads.
                    pass
                elif not failed_recipients:
                    logger.warning(
                        f"Bounce email {message_id} for {account.email_address} did not expose a failed recipient."
                    )
                else:
                    total_bounced += _mark_matching_account_leads_bounced(
                        account,
                        failed_recipients,
                        now=timezone.now(),
                    )
                processed = True
            except Exception as exc:
                logger.error(
                    f"Failed processing bounce email {message_id} for {account.email_address}: {exc}"
                )

            if processed:
                try:
                    if account.provider == 'GOOGLE':
                        mark_gmail_message_as_read(account, message_id)
                    elif account.provider in ('CUSTOM', 'SMTP'):
                        mark_imap_message_as_read(account, message_id)
                except Exception as exc:
                    logger.error(
                        f"Failed to mark bounce email {message_id} as read for {account.email_address}: {exc}"
                    )

    return f"Processed {scanned_messages} bounce emails and marked {total_bounced} campaign leads as BOUNCED."


@shared_task
def verify_oauth_tokens_health():
    """Check active Gmail OAuth connections and notify owners on disconnection."""
    from .oauth_health import verify_oauth_tokens_health as run_health_check

    return run_health_check()
