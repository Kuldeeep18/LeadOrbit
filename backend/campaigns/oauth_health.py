"""Health checks for connected OAuth mailboxes."""
from datetime import timedelta
import logging

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone

from users.models import User

from .gmail_service import _build_service
from .models import ConnectedEmailAccount

logger = logging.getLogger(__name__)

RECONNECT_SUBJECT = "Action Required: Reconnect your mailbox"
PENDING_STATUS = "DISCONNECTED_PENDING"
CLAIM_TTL = timedelta(minutes=5)


def _get_reconnect_recipients(account):
    """Return deduplicated notification emails for a disconnected mailbox.

    Priority:
    1. ``account.connected_by`` when present, active, and email-verified.
    2. Active, email-verified ``ADMIN`` users in ``account.organization``.
    """
    candidates = []
    connected_by = getattr(account, "connected_by", None)
    if (
        connected_by is not None
        and connected_by.is_active
        and connected_by.is_email_verified
    ):
        email = (getattr(connected_by, "email", "") or "").strip()
        if email:
            candidates.append(email)

    if not candidates and account.organization_id is not None:
        admin_emails = (
            User._default_manager.filter(
                organization_id=account.organization_id,
                role=User.ROLE_ADMIN,
                is_active=True,
                is_email_verified=True,
            )
            .exclude(email="")
            .values_list("email", flat=True)
        )
        for email in admin_emails:
            cleaned = (email or "").strip()
            if cleaned:
                candidates.append(cleaned)

    recipients = []
    seen = set()
    for email in candidates:
        key = email.lower()
        if key not in seen:
            seen.add(key)
            recipients.append(email)
    return recipients


def _send_reconnect_warning(account):
    """Send a transactional reconnect warning to the mailbox owner or org admins."""
    recipients = _get_reconnect_recipients(account)
    if not recipients:
        logger.warning(
            "OAuth mailbox %s is disconnected but has no notification recipient.",
            account.pk,
        )
        return False

    frontend_url = (getattr(settings, "FRONTEND_BASE_URL", "") or "").rstrip("/")
    reconnect_url = f"{frontend_url}/settings.html" if frontend_url else "your LeadOrbit mailbox settings"
    message = (
        f"We could not authenticate the connected mailbox {account.email_address}.\n\n"
        "Your campaigns may stop sending until you reconnect this mailbox.\n\n"
        f"Reconnect it here: {reconnect_url}\n\n"
        "If you have already reconnected it, you can ignore this message."
    )
    return send_mail(
        RECONNECT_SUBJECT,
        message,
        getattr(settings, "DEFAULT_FROM_EMAIL", None),
        recipients,
        fail_silently=False,
    )


def _snapshot_matches(current, snapshot):
    """Return True when the account's OAuth credentials and health state match snapshot."""
    return (
        current.access_token == snapshot["access_token"]
        and current.refresh_token == snapshot["refresh_token"]
        and current.token_expiry == snapshot["token_expiry"]
        and current.oauth_health_status == snapshot["oauth_health_status"]
        and current.oauth_health_notified_at == snapshot["oauth_health_notified_at"]
    )


def verify_oauth_tokens_health():
    """Check active Google OAuth mailboxes and notify once per disconnection.

    The stored token_expiry is the short-lived access-token expiry, not a
    refresh-token/re-consent deadline. The Gmail credential helper refreshes
    expired access tokens automatically; a read-only profile request then
    verifies that the refreshed credentials still work.
    """
    account_ids = list(
        ConnectedEmailAccount._default_manager.filter(
            provider="GOOGLE",
            campaigns__status="ACTIVE",
        )
        .values_list("pk", flat=True)
        .distinct()
    )

    checked = 0
    disconnected = 0
    notified = 0

    for account_id in account_ids:
        # Stage A: Retrieve account state in a short transaction without row locks.
        with transaction.atomic():
            account = (
                ConnectedEmailAccount._default_manager.select_related(
                    "connected_by", "organization"
                )
                .only(
                    "pk",
                    "email_address",
                    "provider",
                    "organization_id",
                    "access_token",
                    "refresh_token",
                    "token_expiry",
                    "oauth_health_status",
                    "oauth_health_notified_at",
                    "connected_by__id",
                    "connected_by__email",
                    "connected_by__is_active",
                    "connected_by__is_email_verified",
                    "organization__id",
                )
                .filter(pk=account_id)
                .first()
            )
            if account is None:
                continue

            snapshot = {
                "access_token": account.access_token,
                "refresh_token": account.refresh_token,
                "token_expiry": account.token_expiry,
                "oauth_health_status": account.oauth_health_status,
                "oauth_health_notified_at": account.oauth_health_notified_at,
            }

        # Stage B: External health verification and SMTP delivery outside transactions.
        checked += 1
        try:
            if not account.refresh_token:
                raise ValueError("OAuth refresh token is missing")
            _build_service(account).users().getProfile(userId="me").execute()
        except Exception as exc:
            expected_snapshot = {
                **snapshot,
                "access_token": account.access_token,
                "refresh_token": account.refresh_token,
                "token_expiry": account.token_expiry,
            }
            disconnected += 1
            # Do not log exception text: provider errors can contain request
            # details. Never log access or refresh token values.
            logger.warning(
                "OAuth health check failed for account %s (%s): %s",
                account.pk,
                account.email_address,
                type(exc).__name__,
            )
            if snapshot["oauth_health_status"] != "DISCONNECTED":
                now = timezone.now()
                if (
                    snapshot["oauth_health_status"] == PENDING_STATUS
                    and snapshot["oauth_health_notified_at"] is not None
                    and snapshot["oauth_health_notified_at"] > now - CLAIM_TTL
                ):
                    continue

                # Revalidate and atomically claim the notification with an expiring pending state.
                claimed_at = now
                with transaction.atomic():
                    current = (
                        ConnectedEmailAccount._default_manager.select_for_update()
                        .only(
                            "pk",
                            "access_token",
                            "refresh_token",
                            "token_expiry",
                            "oauth_health_status",
                            "oauth_health_notified_at",
                        )
                        .filter(pk=account_id)
                        .first()
                    )
                    if current is None or not _snapshot_matches(current, expected_snapshot):
                        logger.info(
                            "Skipping stale OAuth disconnect warning for account %s.",
                            account_id,
                        )
                        continue
                    ConnectedEmailAccount._default_manager.filter(pk=account_id).update(
                        oauth_health_status=PENDING_STATUS,
                        oauth_health_notified_at=claimed_at,
                    )

                sent = False
                try:
                    sent = bool(_send_reconnect_warning(account))
                except Exception as email_exc:
                    logger.error(
                        "Could not send OAuth reconnect warning for account %s (%s).",
                        account.pk,
                        type(email_exc).__name__,
                    )
                if sent:
                    with transaction.atomic():
                        current = (
                            ConnectedEmailAccount._default_manager.select_for_update()
                            .only(
                                "pk",
                                "oauth_health_status",
                                "oauth_health_notified_at",
                            )
                            .filter(pk=account_id)
                            .first()
                        )
                        if (
                            current is not None
                            and current.oauth_health_status == PENDING_STATUS
                            and current.oauth_health_notified_at == claimed_at
                        ):
                            ConnectedEmailAccount._default_manager.filter(pk=account_id).update(
                                oauth_health_status="DISCONNECTED",
                                oauth_health_notified_at=timezone.now(),
                            )
                    notified += 1
                else:
                    # Restore the previous status if SMTP did not deliver, keeping it retryable.
                    with transaction.atomic():
                        current = (
                            ConnectedEmailAccount._default_manager.select_for_update()
                            .only(
                                "pk",
                                "oauth_health_status",
                                "oauth_health_notified_at",
                            )
                            .filter(pk=account_id)
                            .first()
                        )
                        if (
                            current is not None
                            and current.oauth_health_status == PENDING_STATUS
                            and current.oauth_health_notified_at == claimed_at
                        ):
                            ConnectedEmailAccount._default_manager.filter(pk=account_id).update(
                                oauth_health_status=snapshot["oauth_health_status"],
                                oauth_health_notified_at=snapshot["oauth_health_notified_at"],
                            )
            continue

        expected_snapshot = {
            **snapshot,
            "access_token": account.access_token,
            "refresh_token": account.refresh_token,
            "token_expiry": account.token_expiry,
        }
        if (
            snapshot["oauth_health_status"] != "HEALTHY"
            or snapshot["oauth_health_notified_at"] is not None
        ):
            # Stage C: Conditional atomic update.
            with transaction.atomic():
                current = (
                    ConnectedEmailAccount._default_manager.select_for_update()
                    .only(
                        "pk",
                        "access_token",
                        "refresh_token",
                        "token_expiry",
                        "oauth_health_status",
                        "oauth_health_notified_at",
                    )
                    .filter(pk=account_id)
                    .first()
                )
                if current is not None and _snapshot_matches(current, expected_snapshot):
                    ConnectedEmailAccount._default_manager.filter(
                        pk=account_id
                    ).update(
                        oauth_health_status="HEALTHY",
                        oauth_health_notified_at=None,
                    )
                else:
                    logger.info(
                        "Skipping stale OAuth healthy update for account %s.",
                        account_id,
                    )

    return {
        "checked": checked,
        "disconnected": disconnected,
        "notified": notified,
    }
