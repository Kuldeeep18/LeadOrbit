"""
Gmail API service helpers.

Handles: token refresh, message composition (MIME), sending via Gmail API,
and inbox polling for reply detection.
"""
import base64
from datetime import timezone as dt_timezone
import logging
import re
from email import policy
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.parser import BytesParser
from email.utils import make_msgid, parseaddr

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from .email_rendering import (
    TEST_HEADER, TEST_MESSAGE_ID_MARKER, build_email_bodies,
    is_test_message_id, is_test_subject, sanitize_header_value,
)

logger = logging.getLogger(__name__)
BOUNCE_SENDER_NAMES = {'mailer-daemon', 'postmaster'}

GMAIL_API_VERSION = 'v1'
BOUNCE_QUERY = (
    'is:unread ('
    'subject:"Undelivered Mail Returned to Sender" '
    'OR subject:"Delivery Status Notification (Failure)" '
    'OR subject:"Mail delivery failed" '
    'OR subject:"Failure Notice" '
    'OR from:mailer-daemon '
    'OR from:postmaster'
    ')'
)
EMAIL_REGEX = re.compile(r'([A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,})', re.IGNORECASE)
FAILED_RECIPIENT_PATTERNS = (
    re.compile(r'final-recipient:\s*rfc822;\s*<?([A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,})>?', re.IGNORECASE),
    re.compile(r'original-recipient:\s*rfc822;\s*<?([A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,})>?', re.IGNORECASE),
    re.compile(r'x-failed-recipients:\s*<?([A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,})>?', re.IGNORECASE),
    re.compile(
        r'delivery to the following recipient(?:s)? failed(?: permanently)?:\s*<?([A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,})>?',
        re.IGNORECASE,
    ),
    re.compile(
        r'the following message to\s*<?([A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,})>?\s*was undeliverable',
        re.IGNORECASE,
    ),
    re.compile(
        r"couldn't be delivered to\s*<?([A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,})>?",
        re.IGNORECASE,
    ),
    re.compile(
        r'address not found:\s*<?([A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,})>?',
        re.IGNORECASE,
    ),
)


def _get_credentials(account):
    """
    Build google.oauth2.credentials.Credentials from a ConnectedEmailAccount.
    Auto-refreshes the token if expired.
    """
    stored_expiry = getattr(account, 'token_expiry', None)
    if stored_expiry is not None and timezone.is_aware(stored_expiry):
        stored_expiry = timezone.make_naive(stored_expiry, dt_timezone.utc)
    creds = Credentials(
        token=account.access_token,
        refresh_token=account.refresh_token,
        token_uri='https://oauth2.googleapis.com/token',
        client_id=settings.GOOGLE_CLIENT_ID,
        client_secret=settings.GOOGLE_CLIENT_SECRET,
        scopes=settings.GOOGLE_SCOPES,
        expiry=stored_expiry,
    )
    if creds.expired and creds.refresh_token:
        from google.auth.transport.requests import Request
        original_access_token = account.access_token
        original_refresh_token = account.refresh_token
        original_token_expiry = getattr(account, 'token_expiry', None)
        creds.refresh(Request())
        new_expiry = original_token_expiry
        if creds.expiry:
            expiry = creds.expiry
            if timezone.is_naive(expiry):
                expiry = timezone.make_aware(expiry, dt_timezone.utc)
            new_expiry = expiry
        # Persist the refreshed token conditionally so a concurrent reconnect is not overwritten.
        with transaction.atomic():
            manager = account.__class__._default_manager
            current = (
                manager.select_for_update()
                .only('pk', 'access_token', 'refresh_token', 'token_expiry')
                .filter(pk=account.pk)
                .first()
            )
            if (
                current is not None
                and current.access_token == original_access_token
                and current.refresh_token == original_refresh_token
                and current.token_expiry == original_token_expiry
            ):
                manager.filter(pk=account.pk).update(
                    access_token=creds.token,
                    token_expiry=new_expiry,
                )
                account.access_token = creds.token
                account.token_expiry = new_expiry
            else:
                logger.info(
                    "Skipping stale OAuth token refresh persistence for account %s; credentials changed concurrently.",
                    account.pk,
                )
    return creds


def _build_service(account):
    """Return an authenticated Gmail API service object."""
    creds = _get_credentials(account)
    return build('gmail', GMAIL_API_VERSION, credentials=creds)


def _decode_gmail_raw_message(raw_message):
    """Decode a Gmail API raw message payload into an email.message object."""
    if not raw_message:
        return None

    padded = raw_message + ('=' * (-len(raw_message) % 4))
    raw_bytes = base64.urlsafe_b64decode(padded.encode('utf-8'))
    return BytesParser(policy=policy.default).parsebytes(raw_bytes)


def _extract_text_from_message(message):
    """Collect relevant text content from a parsed MIME message."""
    if message is None:
        return ''

    parts = []
    for part in message.walk():
        content_type = part.get_content_type()
        if content_type not in {'text/plain', 'text/html', 'message/delivery-status'}:
            continue

        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True)
            if isinstance(payload, bytes):
                charset = part.get_content_charset() or 'utf-8'
                content = payload.decode(charset, errors='ignore')
            else:
                content = payload or ''

        if isinstance(content, list):
            content = '\n'.join(str(item) for item in content)
        parts.append(str(content))

    return '\n'.join(parts)


def is_test_bounce(message):
    if message is None:
        return False
    for part in message.walk():
        if (
            part.get(TEST_HEADER) == '1'
            or is_test_subject(part.get('Subject'))
            or is_test_message_id(part.get('Message-ID'))
            or is_test_message_id(part.get('Original-Message-ID'))
        ):
            return True
    text = _extract_text_from_message(message)
    return bool(
        re.search(r'(?im)^\s*(?:Original-)?Message-ID:.*\.leadorbit-test@', text)
        or re.search(r'(?im)^\s*Subject:\s*\[TEST\]', text)
        or re.search(r'(?im)^\s*X-LeadOrbit-Test:\s*1\s*$', text)
    )


def _normalize_email_list(values, account_email=None):
    """Normalize parsed addresses and drop duplicates plus sender/bounce aliases."""
    ignored = {(account_email or '').strip().lower(), 'mailer-daemon', 'postmaster'}
    normalized = []
    seen = set()

    for value in values:
        email = (value or '').strip().strip('<>').lower()
        if not email or email in ignored or email in seen:
            continue
        seen.add(email)
        normalized.append(email)

    return normalized


def _extract_failed_recipients(message, account_email=None):
    """Extract intended failed-recipient addresses from a bounce message."""
    if message is None:
        return []

    headers_text = '\n'.join(f'{key}: {value}' for key, value in message.items())
    body_text = _extract_text_from_message(message)
    combined_text = f'{headers_text}\n{body_text}'

    matches = []
    for pattern in FAILED_RECIPIENT_PATTERNS:
        matches.extend(pattern.findall(combined_text))

    if matches:
        return _normalize_email_list(matches, account_email=account_email)

    fallback_emails = _normalize_email_list(
        EMAIL_REGEX.findall(combined_text),
        account_email=account_email,
    )
    # Fail closed when free-text scanning finds multiple candidates.
    return fallback_emails if len(fallback_emails) == 1 else []


def build_unsubscribe_url(lead):
    """
    Build a signed unsubscribe URL for a lead using the backend base URL.
    """
    from .utils import generate_unsubscribe_token

    token = generate_unsubscribe_token(lead.id)
    return f"{settings.BACKEND_BASE_URL}/api/v1/unsubscribe/{lead.id}/{token}/"


def add_reply_headers(message, references):
    """MIME uses angle-bracketed RFC IDs, never Gmail API resource IDs."""
    ids = [f"<{value.strip('<>')}>" for value in references or ()]
    if ids:
        message['In-Reply-To'] = ids[-1]
        message['References'] = ' '.join(ids)


def send_gmail(account, to_email, subject, body_html, unsubscribe_url=None, thread_id=None,
               *, references=None, return_metadata=False, is_test=False):
    """
    Compose and send an email via the Gmail API.

    Returns the Gmail resource ID unless the caller requests threading metadata.
    """
    html_body, text_body = build_email_bodies(body_html, unsubscribe_url)
    service = _build_service(account)

    safe_to_email = sanitize_header_value(to_email)
    safe_subject = sanitize_header_value(subject)

    message = MIMEMultipart('alternative')
    message['to'] = safe_to_email
    message['from'] = sanitize_header_value(account.email_address)
    message['subject'] = safe_subject
    message['Message-ID'] = make_msgid(
        domain=(account.email_address.rsplit('@', 1)[-1]
                if '@' in (account.email_address or '') else None),
        idstring=TEST_MESSAGE_ID_MARKER if is_test else None,
    )
    if is_test:
        message[TEST_HEADER] = '1'
    add_reply_headers(message, references)
    if unsubscribe_url:
        message['List-Unsubscribe'] = f"<{unsubscribe_url}>"
        # RFC 8058 one-click unsubscribe, which Gmail and Yahoo require from bulk senders.
        message['List-Unsubscribe-Post'] = 'List-Unsubscribe=One-Click'
    message.attach(MIMEText(text_body, 'plain'))
    message.attach(MIMEText(html_body, 'html'))

    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    body = {'raw': raw}
    if thread_id:
        body['threadId'] = thread_id

    sent = service.users().messages().send(userId='me', body=body).execute()
    logger.info(f"Gmail sent → {safe_to_email} | messageId={sent.get('id')}")
    if return_metadata:
        return {
            'id': sent['id'],
            'threadId': sent.get('threadId'),
            'rfc_id': message['Message-ID'].strip('<>'),
        }
    return sent.get('id')


def check_for_replies(account, sent_message_ids, *, include_identity=False, message_thread_ids=None):
    """
    Poll the Gmail inbox for replies to any of the given message IDs.

    Returns a dict: { sent_message_id: reply_snippet, ... }
    Only includes IDs that actually received a reply.
    With include_identity, values are dictionaries containing the inbound ID and snippet.
    When message_thread_ids maps a sent message ID to a Gmail thread ID, the thread is
    fetched directly without calling messages().get().
    """
    service = _build_service(account)
    replies = {}
    thread_map = message_thread_ids or {}

    threads = {}
    discovered_message_threads = {}
    unique_msg_ids = list(dict.fromkeys(sent_message_ids))
    # Process mapped IDs first so earlier messages already present in those threads
    # can reuse the fetched thread without extra messages().get() calls.
    ordered_msg_ids = [
        *[mid for mid in unique_msg_ids if mid in thread_map],
        *[mid for mid in unique_msg_ids if mid not in thread_map],
    ]
    for msg_id in ordered_msg_ids:
        try:
            thread_id = thread_map.get(msg_id) or discovered_message_threads.get(msg_id)
            if not thread_id:
                # Fall back to looking up the message when no thread ID was persisted.
                original = service.users().messages().get(
                    userId='me', id=msg_id, format='metadata',
                    metadataHeaders=['Message-ID']
                ).execute()
                thread_id = original.get('threadId')
                if not thread_id:
                    continue

            # Get the thread once per unique thread ID.
            if thread_id not in threads:
                thread = service.users().threads().get(
                    userId='me', id=thread_id, format='metadata', metadataHeaders=['From']
                ).execute()
                threads[thread_id] = thread
                for tm in thread.get('messages', []):
                    tm_id = tm.get('id')
                    if tm_id:
                        discovered_message_threads.setdefault(tm_id, thread_id)
            thread = threads[thread_id]

            # The newest message from someone else in the thread is the reply.
            for m in reversed(thread.get('messages', [])):
                if m.get('id') != msg_id and _is_reply_from_recipient(m, account.email_address):
                    snippet = m.get('snippet', '(reply detected)')
                    if include_identity:
                        if not m.get('id'):
                            continue
                        replies[msg_id] = {'id': m['id'], 'text': snippet, 'internal_date': m.get('internalDate')}
                    else:
                        replies[msg_id] = snippet
                    break
        except Exception as e:
            logger.warning(f"Error checking reply for {msg_id}: {e}")

    return replies


def _is_reply_from_recipient(message, account_email):
    """
    Gmail threads bounce notices and the sender's own follow-ups with the
    original message; neither of those is a reply from the lead. Drafts,
    trashed messages and messages without a usable From header are not
    replies either.
    """
    if {'SENT', 'DRAFT', 'TRASH'} & set(message.get('labelIds') or []):
        return False
    headers = (message.get('payload') or {}).get('headers') or []
    sender = next((h.get('value') or '' for h in headers if (h.get('name') or '').lower() == 'from'), '')
    address = parseaddr(sender)[1].strip().lower()
    if not address:
        return False
    if account_email and address == account_email.strip().lower():
        return False
    return address.split('@', 1)[0] not in BOUNCE_SENDER_NAMES


def find_gmail_bounce_candidates(account, max_results=25):
    """
    Return unread bounce-like Gmail messages and any failed recipients parsed from them.
    """
    service = _build_service(account)
    response = service.users().messages().list(
        userId='me',
        q=BOUNCE_QUERY,
        maxResults=max_results,
    ).execute()

    candidates = []
    for item in response.get('messages', []):
        message_id = item.get('id')
        if not message_id:
            continue

        try:
            raw_message = service.users().messages().get(
                userId='me',
                id=message_id,
                format='raw',
            ).execute()
            parsed = _decode_gmail_raw_message(raw_message.get('raw'))
            candidates.append(
                {
                    'message_id': message_id,
                    'subject': parsed.get('Subject', '') if parsed else '',
                    'is_test': is_test_bounce(parsed),
                    'failed_recipients': _extract_failed_recipients(
                        parsed,
                        account_email=account.email_address,
                    ),
                }
            )
        except Exception as exc:
            logger.warning(f"Skipping Gmail bounce candidate {message_id}: {exc}")
            continue

    return candidates


def mark_gmail_message_as_read(account, message_id):
    """Remove the UNREAD label from a Gmail message after processing it."""
    if not message_id:
        return

    service = _build_service(account)
    service.users().messages().modify(
        userId='me',
        id=message_id,
        body={'removeLabelIds': ['UNREAD']},
    ).execute()
