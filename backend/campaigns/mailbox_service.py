import imaplib
import logging
import smtplib
import ssl
import ipaddress
import socket
from email import policy
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.parser import BytesParser
from email.utils import formataddr, make_msgid

from .email_rendering import (
    TEST_HEADER,
    TEST_MESSAGE_ID_MARKER,
    build_email_bodies,
    sanitize_header_value,
    validate_public_mail_host,
)
from .gmail_service import _extract_failed_recipients, add_reply_headers, is_test_bounce

logger = logging.getLogger(__name__)
IMAP_TIMEOUT_SECONDS = 20

BOUNCE_SUBJECT_KEYWORDS = (
    'undelivered mail returned to sender',
    'delivery status notification (failure)',
    'mail delivery failed',
    'failure notice',
    'returned mail',
    'delivery has failed',
)
BOUNCE_FROM_KEYWORDS = ('mailer-daemon', 'postmaster')


def _smtp_login_parts(account):
    """Return the SMTP username/password pair for a connected mailbox."""
    return (
        (account.smtp_username or account.email_address or '').strip(),
        account.smtp_password or '',
    )

def _imap_login_parts(account):
    """Return the IMAP username/password pair for a connected mailbox."""
    return (
        (account.imap_username or account.email_address or '').strip(),
        account.imap_password or '',
    )

def _create_pinned_socket(ip, port, timeout):
    """Connect directly to a validated numeric IP without DNS resolution."""

    address = ipaddress.ip_address(ip)
    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET

    sock = socket.socket(family, socket.SOCK_STREAM)

    try:
        sock.settimeout(timeout)

        destination = (
            (str(address), port, 0, 0)
            if address.version == 6
            else (str(address), port)
        )

        sock.connect(destination)
        return sock

    except BaseException:
        sock.close()
        raise


class _PinnedSMTP(smtplib.SMTP):
    def __init__(self, host, port, *, pinned_ip, **kwargs):
        self._pinned_ip = pinned_ip
        super().__init__(host, port, **kwargs)
    def _get_socket(self, host, port, timeout):
        return _create_pinned_socket(self._pinned_ip, port, timeout)


class _PinnedSMTP_SSL(smtplib.SMTP_SSL):
    def __init__(self, host, port, *, pinned_ip, **kwargs):
        self._pinned_ip = pinned_ip
        super().__init__(host, port, **kwargs)

    def _get_socket(self, host, port, timeout):
        sock = _create_pinned_socket(self._pinned_ip, port, timeout)
        try:
            return self.context.wrap_socket(
                sock, server_hostname=self._host
            )
        except BaseException:
            sock.close()
            raise


def _connect_smtp(account):
    """Open and authenticate an SMTP client using the account settings."""
    if not account.smtp_use_ssl and not account.smtp_use_tls:
        raise ValueError('SMTP requires SSL or STARTTLS.')
    hostname, pinned_ip = validate_public_mail_host(
        account.smtp_host, account.smtp_port, require_resolution=True
    )
    context = ssl.create_default_context()

    if account.smtp_use_ssl:
        client = _PinnedSMTP_SSL(
            hostname,
            account.smtp_port,
            pinned_ip=pinned_ip,
            timeout=20,
            context=context,
        )
    else:
        client = _PinnedSMTP(
            hostname,
            account.smtp_port,
            pinned_ip=pinned_ip,
            timeout=20,
        )
        client.ehlo()
        if account.smtp_use_tls:
            client.starttls(context=context)
            client.ehlo()

    username, password = _smtp_login_parts(account)
    if username or password:
        client.login(username, password)
    return client


def send_smtp_email(account, to_email, subject, body_html, unsubscribe_url=None, *, references=None, is_test=False):
    """
    Send an HTML email via a custom SMTP account and return the RFC Message-ID.
    """
    safe_to_email = sanitize_header_value(to_email)
    safe_subject = sanitize_header_value(subject)
    safe_from_email = sanitize_header_value(account.email_address)

    message = MIMEMultipart('alternative')
    message['To'] = safe_to_email
    message['From'] = formataddr(('LeadOrbit', safe_from_email))
    message['Subject'] = safe_subject

    message_id = make_msgid(
        domain=(account.email_address.split('@', 1)[-1] if '@' in account.email_address else None),
        idstring=TEST_MESSAGE_ID_MARKER if is_test else None,
    )
    message['Message-ID'] = message_id
    if is_test:
        message[TEST_HEADER] = '1'
    add_reply_headers(message, references)

    if unsubscribe_url:
        safe_unsubscribe_url = sanitize_header_value(unsubscribe_url)
        if safe_unsubscribe_url:
            message['List-Unsubscribe'] = f"<{safe_unsubscribe_url}>"
            # RFC 8058 one-click unsubscribe, which Gmail and Yahoo require from bulk senders.
            message['List-Unsubscribe-Post'] = 'List-Unsubscribe=One-Click'

    html_body, text_body = build_email_bodies(body_html, unsubscribe_url)
    message.attach(MIMEText(text_body, 'plain'))
    message.attach(MIMEText(html_body, 'html'))

    client = _connect_smtp(account)
    try:
        client.sendmail(safe_from_email, [safe_to_email], message.as_string())
    finally:
        try:
            client.quit()
        except Exception:
            client.close()

    logger.info(f"SMTP sent to {safe_to_email} | messageId={message_id}")
    return message_id.strip('<>')

class _PinnedIMAP4(imaplib.IMAP4):
    def __init__(self, host, port, *, pinned_ip, **kwargs):
        self._pinned_ip = pinned_ip
        super().__init__(host, port, **kwargs)

    def _create_socket(self, timeout):
        return _create_pinned_socket(
            self._pinned_ip, self.port, timeout
        )


class _PinnedIMAP4_SSL(imaplib.IMAP4_SSL):
    def __init__(self, host, port, *, pinned_ip, **kwargs):
        self._pinned_ip = pinned_ip
        super().__init__(host, port, **kwargs)

    def _create_socket(self, timeout):
        sock = _create_pinned_socket(
            self._pinned_ip, self.port, timeout
        )
        try:
            return self.ssl_context.wrap_socket(
                sock, server_hostname=self.host
            )
        except BaseException:
            sock.close()
            raise


def _connect_imap(account):
    """Open and authenticate an IMAP client using the account settings."""
    hostname, pinned_ip = validate_public_mail_host(
        account.imap_host, account.imap_port, require_resolution=True
    )
    context = ssl.create_default_context()
    if account.imap_use_ssl:
        client = _PinnedIMAP4_SSL(
            hostname,
            account.imap_port,
            pinned_ip=pinned_ip,
            ssl_context=context,
            timeout=IMAP_TIMEOUT_SECONDS,
        )
        username, password = _imap_login_parts(account)
        client.login(username, password)
        return client

    client = _PinnedIMAP4(
        hostname,
        account.imap_port,
        pinned_ip=pinned_ip,
        timeout=IMAP_TIMEOUT_SECONDS,
    )
    try:
        client.starttls(ssl_context=context)
        username, password = _imap_login_parts(account)
        client.login(username, password)
    except Exception:
        try:
            client.shutdown()
        except Exception:
            pass
        raise
    return client


def _bounce_search_criteria():
    """IMAP SEARCH keys matching the unread messages `_looks_like_bounce` accepts."""
    keys = [f'SUBJECT "{keyword}"' for keyword in BOUNCE_SUBJECT_KEYWORDS]
    keys += [f'FROM "{keyword}"' for keyword in BOUNCE_FROM_KEYWORDS]
    # OR is a prefix operator that takes exactly two keys, so n keys need n - 1 of them.
    return f"UNSEEN {'OR ' * (len(keys) - 1)}{' '.join(keys)}"


def _looks_like_bounce(message):
    """Heuristically identify common bounce messages from subject or sender."""
    subject = str(message.get('Subject', '') or '').lower()
    from_value = str(message.get('From', '') or '').lower()
    return any(keyword in subject for keyword in BOUNCE_SUBJECT_KEYWORDS) or any(
        keyword in from_value for keyword in BOUNCE_FROM_KEYWORDS
    )


def _extract_raw_bytes(fetch_data):
    """Pull the RFC822 byte payload out of an IMAP fetch response."""
    for item in fetch_data or []:
        if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], bytes):
            return item[1]
    return b''


def find_imap_bounce_candidates(account, max_results=25):
    """
    Return unread IMAP bounce-like messages and parsed failed recipients.
    """
    client = _connect_imap(account)
    try:
        status, _ = client.select('INBOX')
        if status != 'OK':
            return []

        # The server filters by header, so ordinary unread mail is never downloaded and
        # cannot push an older bounce out of the max_results window.
        status, data = client.uid('search', None, _bounce_search_criteria())
        if status != 'OK':
            logger.warning(f"IMAP bounce search was rejected for {account.email_address}: {status}")
            return []

        message_ids = [item.decode('utf-8') for item in (data[0] or b'').split() if item]
        candidates = []
        for message_id in reversed(message_ids):
            if len(candidates) >= max_results:
                break
            # BODY.PEEK leaves the \Seen flag alone; fetching RFC822 would mark every
            # unread message in the user's inbox as read, bounce or not.
            status, fetch_data = client.uid('fetch', message_id, '(BODY.PEEK[])')
            if status != 'OK':
                continue

            try:
                raw_bytes = _extract_raw_bytes(fetch_data)
                if not raw_bytes:
                    continue

                parsed = BytesParser(policy=policy.default).parsebytes(raw_bytes)
                if not _looks_like_bounce(parsed):
                    continue

                candidates.append(
                    {
                        'message_id': message_id,
                        'subject': str(parsed.get('Subject', '') or ''),
                        'is_test': is_test_bounce(parsed),
                        'failed_recipients': _extract_failed_recipients(
                            parsed,
                            account_email=account.email_address,
                        ),
                    }
                )
            except Exception as exc:
                logger.warning(f"Skipping IMAP bounce candidate {message_id}: {exc}")
                continue

        return candidates[::-1]
    finally:
        try:
            client.close()
        except Exception:
            pass
        try:
            client.logout()
        except Exception:
            pass


def mark_imap_message_as_read(account, message_id):
    """
    Mark an IMAP message as seen using its UID.
    """
    if not message_id:
        return

    client = _connect_imap(account)
    try:
        client.select('INBOX')
        client.uid('store', str(message_id), '+FLAGS', '(\\Seen)')
    finally:
        try:
            client.close()
        except Exception:
            pass
        try:
            client.logout()
        except Exception:
            pass
