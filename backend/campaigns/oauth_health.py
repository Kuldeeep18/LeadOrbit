"""Health checks for connected OAuth mailboxes."""
import logging

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction

from .gmail_service import _build_service
from .models import ConnectedEmailAccount

logger = logging.getLogger(__name__)

RECONNECT_SUBJECT = "Action Required: Reconnect your mailbox"


def _send_reconnect_warning(account):
    """Send a transactional reconnect warning to the mailbox owner."""
    recipient = (getattr(account.connected_by, "email", "") or "").strip()
    if not recipient:
        logger.warning(
            "OAuth mailbox %s is disconnected but has no notification recipient.",
            account.pk,
        )
        return False

    frontend_url = (getattr(settings, "FRONTEND_BASE_URL", "") or "").rstrip("/")
    reconnect_url = f"{frontend_url}/settings" if frontend_url else "your LeadOrbit mailbox settings"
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
        [recipient],
        fail_silently=False,
    )


def verify_oauth_tokens_health():
    """Check active Google OAuth mailboxes and notify once per disconnection.

    The stored token_expiry is the short-lived access-token expiry, not a
    refresh-token/re-consent deadline. The Gmail credential helper refreshes
    expired access tokens automatically; a read-only profile request then
    verifies that the refreshed credentials still work.
    """
    account_ids = (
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

    for account_id in account_ids.iterator():
        with transaction.atomic():
            try:
                account = (
                    ConnectedEmailAccount._default_manager.select_for_update()
                    .select_related("connected_by")
                    .get(pk=account_id)
                )
            except ConnectedEmailAccount.DoesNotExist:
                continue

            checked += 1
            try:
                if not account.refresh_token:
                    raise ValueError("OAuth refresh token is missing")
                _build_service(account).users().getProfile(userId="me").execute()
            except Exception as exc:
                disconnected += 1
                # Do not log exception text: provider errors can contain request
                # details. Never log access or refresh token values.
                logger.warning(
                    "OAuth health check failed for account %s (%s): %s",
                    account.pk,
                    account.email_address,
                    type(exc).__name__,
                )
                if account.oauth_health_status != "DISCONNECTED":
                    try:
                        sent = _send_reconnect_warning(account)
                    except Exception as email_exc:
                        logger.error(
                            "Could not send OAuth reconnect warning for account %s (%s).",
                            account.pk,
                            type(email_exc).__name__,
                        )
                        continue
                    if sent:
                        account.oauth_health_status = "DISCONNECTED"
                        account.oauth_health_notified_at = __import__(
                            "django.utils.timezone", fromlist=["now"]
                        ).now()
                        account.save(
                            update_fields=[
                                "oauth_health_status",
                                "oauth_health_notified_at",
                            ]
                        )
                        notified += 1
                continue

            if (
                account.oauth_health_status != "HEALTHY"
                or account.oauth_health_notified_at is not None
            ):
                account.oauth_health_status = "HEALTHY"
                account.oauth_health_notified_at = None
                account.save(
                    update_fields=[
                        "oauth_health_status",
                        "oauth_health_notified_at",
                    ]
                )

    return {
        "checked": checked,
        "disconnected": disconnected,
        "notified": notified,
    }
