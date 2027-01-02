"""
Turn a campaign step body into the HTML and plain-text parts of an outgoing email.

The campaign builder stores what people type into a textarea: plain text with
line breaks. Sent unchanged as text/html, every line break collapses and the
email arrives as one paragraph, so plain text is converted to simple HTML
first. Bodies that already contain markup (pasted HTML templates) are kept.
"""
import html
import re
from types import SimpleNamespace

from bs4 import BeautifulSoup, Comment

HTML_TAG_PATTERN = re.compile(
    r'<\s*/?\s*(p|br|div|a|table|tr|td|span|strong|b|em|i|u|ul|ol|li|h[1-6]|img|html|body)\b[^>]*>',
    re.IGNORECASE,
)
URL_PATTERN = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)
# Characters that usually end the sentence around a URL rather than the URL itself.
TRAILING_URL_PUNCTUATION = '.,;:!?)]}'
BLOCK_TAGS = ('p', 'div', 'li', 'tr', 'table', 'ul', 'ol', 'blockquote', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6')


def looks_like_html(text):
    return bool(HTML_TAG_PATTERN.search(text or ''))


def _trim_trailing_url_punctuation(url):
    """Strip trailing sentence punctuation while keeping balanced URL parentheses."""
    while url:
        last = url[-1]
        if last == ')':
            if url.count(')') > url.count('('):
                url = url[:-1]
                continue
            break
        if last in TRAILING_URL_PUNCTUATION:
            url = url[:-1]
            continue
        break
    return url


def _escape_and_linkify(line):
    parts = []
    position = 0
    for match in URL_PATTERN.finditer(line):
        url = _trim_trailing_url_punctuation(match.group(0))
        start = match.start()
        escaped_url = html.escape(url)
        parts.append(html.escape(line[position:start]))
        parts.append(f'<a href="{escaped_url}">{escaped_url}</a>')
        position = start + len(url)
    parts.append(html.escape(line[position:]))
    return ''.join(parts)


def plain_text_to_html(text):
    """Escape a plain-text body and keep its paragraphs, line breaks and links."""
    if not text or looks_like_html(text):
        return text or ''
    normalized = text.replace('\r\n', '\n').replace('\r', '\n').strip()
    paragraphs = re.split(r'\n\s*\n', normalized)
    return '\n'.join(
        '<p style="margin:0 0 1em 0;">'
        + '<br>\n'.join(_escape_and_linkify(line) for line in paragraph.split('\n'))
        + '</p>'
        for paragraph in paragraphs
    )


def html_to_text(html_body):
    """Plain-text alternative of an HTML body: keeps line breaks and spells out link targets."""
    soup = BeautifulSoup(html_body or '', 'html.parser')
    for tag in soup(['style', 'script', 'head', 'title']):
        tag.decompose()
    for comment in soup.find_all(string=lambda value: isinstance(value, Comment)):
        comment.extract()
    # HTML whitespace is not significant; line breaks come from <br> and block tags below.
    for node in soup.find_all(string=True):
        node.replace_with(re.sub(r'\s+', ' ', str(node)))
    for link in soup.find_all('a', href=True):
        label = link.get_text(' ', strip=True)
        href = link['href']
        link.replace_with(href if not label or URL_PATTERN.fullmatch(label) else f'{label} ({href})')
    for line_break in soup.find_all('br'):
        line_break.replace_with('\n')
    for block in soup.find_all(BLOCK_TAGS):
        block.insert_after('\n\n')
    text = soup.get_text()
    text = re.sub(r'[ \t]*\n[ \t]*', '\n', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def unsubscribe_footer_html(unsubscribe_url):
    url = html.escape(unsubscribe_url)
    return (
        '<div style="margin-top:24px;padding-top:16px;border-top:1px solid #e5e7eb;'
        'font-size:0.9em;color:#6b7280;line-height:1.5;">'
        "If you'd like to stop receiving these emails, "
        f'<a href="{url}" style="color:#1d4ed8;text-decoration:none;">unsubscribe here</a>.'
        '</div>'
    )


def build_email_bodies(body_html, unsubscribe_url=None):
    """Return the (html, text) parts of an outgoing email, with the unsubscribe footer when given."""
    text = html_to_text(body_html)
    if unsubscribe_url:
        body_html = f'{body_html}{unsubscribe_footer_html(unsubscribe_url)}'
        text = f'{text}\n\n--\nTo stop receiving these emails, unsubscribe here: {unsubscribe_url}'
    return body_html, text

TEST_SUBJECT_PREFIX = '[TEST]'
TEST_MESSAGE_ID_MARKER = 'leadorbit-test'
TEST_HEADER = 'X-LeadOrbit-Test'

SAMPLE_LEAD_DEFAULTS = {
    'first_name': 'Alex',
    'last_name': 'Morgan',
    'company': 'Example Company',
    'email': 'alex@example.test',
    'custom_variables': {},
}


def sanitize_header_value(value):
    """Strip CR/LF and ASCII control characters from MIME header values."""
    if value is None:
        return ''
    return re.sub(r'[\x00-\x1f\x7f]+', ' ', str(value)).strip()


def validate_public_mail_host(host, port, *, require_resolution=True):
    """Validate mail hosts and return the normalized hostname and pinned IP."""
    import ipaddress
    import socket

    cleaned = (host or '').strip().lower().rstrip('.')
    try:
        cleaned = cleaned.encode('idna').decode('ascii').lower().rstrip('.')
    except UnicodeError as exc:
        raise ValueError('Invalid mail host.') from exc

    if (
        not cleaned
        or cleaned in ('localhost', 'ip6-localhost', 'arpa')
        or cleaned.endswith(('.localhost', '.local', '.internal', '.arpa'))
    ):
        raise ValueError('Unsafe or private mail host is not allowed.')

    try:
        ip_obj = ipaddress.ip_address(cleaned.strip('[]'))
        ip_obj = getattr(ip_obj, 'ipv4_mapped', None) or ip_obj
        if not ip_obj.is_global or ip_obj.is_multicast or ip_obj.is_reserved:
            raise ValueError('Unsafe or private mail host is not allowed.')
        return cleaned.strip('[]'), str(ip_obj)
    except ValueError as exc:
        if 'Unsafe or private' in str(exc):
            raise

    try:
        addr_info = socket.getaddrinfo(cleaned, port, type=socket.SOCK_STREAM)
    except OSError:
        if require_resolution:
            raise ValueError('Could not resolve mail host.')
        return

    if not addr_info:
        if require_resolution:
            raise ValueError('Could not resolve mail host.')
        return

    validated_ips = []

    for _, _, _, _, sockaddr in addr_info:
        ip_str = sockaddr[0].split('%')[0]
        ip_obj = ipaddress.ip_address(ip_str)
        ip_obj = getattr(ip_obj, 'ipv4_mapped', None) or ip_obj
        if not ip_obj.is_global or ip_obj.is_multicast or ip_obj.is_reserved:
            raise ValueError('Unsafe or private mail host is not allowed.')

        validated_ips.append(str(ip_obj))

    return cleaned, validated_ips[0]


def render_step_preview(step, sample_lead=None):
    """Render an email step without AI, database lead creation or campaign tracking."""
    from .ai import render_merge_tags

    sample = SimpleNamespace(**{**SAMPLE_LEAD_DEFAULTS, **(sample_lead or {})})
    subject, body = render_merge_tags(step.template_subject, step.template_body, sample)
    # Neither a stored subject nor substituted sample data may inject MIME headers.
    subject = sanitize_header_value(subject)
    if not subject.startswith(TEST_SUBJECT_PREFIX):
        subject = f'{TEST_SUBJECT_PREFIX} {subject}'.rstrip()
    html_body, text_body = build_email_bodies(plain_text_to_html(body))
    return {
        'subject': subject, 'html': html_body, 'text': text_body,
        'preview_html': safe_preview_html(html_body),
    }


UNSAFE_CSS_STYLE_PATTERN = re.compile(
    r'(url\s*\(|image-set\s*\(|expression\s*\(|@import|behavior\s*:|-moz-binding\s*:)',
    re.IGNORECASE,
)

_CSS_HEX_DIGITS = frozenset('0123456789abcdefABCDEF')


def _decode_css_escapes(text):
    """Decode CSS backslash escapes (hex and literal) per CSS Syntax Level 3."""
    out = []
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if ch != '\\':
            out.append(ch)
            i += 1
            continue

        if i + 1 >= length:
            out.append('\ufffd')
            break

        nxt = text[i + 1]
        if nxt == '\r' and i + 2 < length and text[i + 2] == '\n':
            i += 3
            continue
        if nxt in ('\n', '\r', '\f'):
            i += 2
            continue

        if nxt in _CSS_HEX_DIGITS:
            j = i + 1
            end = min(length, j + 6)
            while j < end and text[j] in _CSS_HEX_DIGITS:
                j += 1
            codepoint = int(text[i + 1:j], 16)
            # CSS consumes a single optional whitespace character after a hex escape.
            if j < length:
                if text[j] == '\r' and j + 1 < length and text[j + 1] == '\n':
                    j += 2
                elif text[j] in (' ', '\t', '\n', '\r', '\f'):
                    j += 1
            if codepoint == 0 or codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
                out.append('\ufffd')
            else:
                out.append(chr(codepoint))
            i = j
            continue

        out.append(nxt)
        i += 2

    return ''.join(out)


def _strip_css_comments(text):
    """Strip CSS comments outside quoted strings and report if an unclosed comment exists."""
    out = []
    quote = None
    i = 0
    length = len(text)

    while i < length:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < length else ''

        if quote is not None:
            out.append(ch)
            if ch == '\\' and nxt:
                out.append(nxt)
                i += 2
                continue
            if ch == quote or ch in ('\n', '\r', '\f'):
                quote = None
            i += 1
            continue

        if ch == '\\' and nxt:
            out.append(ch)
            out.append(nxt)
            i += 2
            continue

        if ch in ('"', "'"):
            quote = ch
            out.append(ch)
            i += 1
            continue

        if ch == '/' and nxt == '*':
            close_idx = text.find('*/', i + 2)
            if close_idx == -1:
                return ''.join(out), True
            i = close_idx + 2
            continue

        out.append(ch)
        i += 1

    return ''.join(out), False


def _normalize_css_for_security_check(declaration):
    """Normalize CSS comments, NULs, and backslash escapes for unsafe-pattern detection."""
    without_comments, has_unclosed_comment = _strip_css_comments(declaration)
    decoded = _decode_css_escapes(without_comments).replace('\x00', '')
    return decoded, has_unclosed_comment


def _split_css_declarations(style_value):
    """Split an inline CSS string on top-level semicolons outside quotes and comments."""
    declarations = []
    current = []
    quote = None
    in_comment = False
    i = 0
    length = len(style_value)

    while i < length:
        ch = style_value[i]
        nxt = style_value[i + 1] if i + 1 < length else ''

        if in_comment:
            current.append(ch)
            if ch == '*' and nxt == '/':
                current.append(nxt)
                in_comment = False
                i += 2
                continue
            i += 1
            continue

        if quote is not None:
            current.append(ch)
            if ch == '\\' and nxt:
                current.append(nxt)
                i += 2
                continue
            if ch == quote or ch in ('\n', '\r', '\f'):
                quote = None
            i += 1
            continue

        if ch == '\\' and nxt:
            current.append(ch)
            current.append(nxt)
            i += 2
            continue

        if ch == '/' and nxt == '*':
            current.append(ch)
            current.append(nxt)
            in_comment = True
            i += 2
            continue

        if ch in ('"', "'"):
            quote = ch
            current.append(ch)
            i += 1
            continue

        if ch == ';':
            declarations.append(''.join(current))
            current = []
            i += 1
            continue

        current.append(ch)
        i += 1

    if current:
        declarations.append(''.join(current))
    return declarations


def _sanitize_inline_style(style_value):
    """Drop inline CSS declarations that reference external resources or active code."""
    if not style_value:
        return ''
    safe_declarations = []
    for declaration in _split_css_declarations(str(style_value)):
        cleaned = declaration.strip()
        if not cleaned:
            continue
        normalized, has_unclosed_comment = _normalize_css_for_security_check(cleaned)
        if (
            has_unclosed_comment
            or UNSAFE_CSS_STYLE_PATTERN.search(normalized)
            or UNSAFE_CSS_STYLE_PATTERN.search(cleaned)
        ):
            continue
        safe_declarations.append(cleaned)
    return '; '.join(safe_declarations)


def safe_preview_html(body_html):
    """Keep layout and text, but remove active markup and external resources."""
    soup = BeautifulSoup(body_html, 'html.parser')
    allowed_tags = set(BLOCK_TAGS) | {
        'br', 'span', 'strong', 'b', 'em', 'i', 'u', 'a', 'img', 'hr',
        'thead', 'tbody', 'tfoot', 'td', 'th', 'pre', 'code',
    }
    allowed_attrs = {'style', 'width', 'height', 'align', 'valign', 'colspan', 'rowspan', 'alt'}
    for tag in list(soup.find_all(True)):
        if not tag.name:
            continue  # Already removed with its parent.
        if tag.name in {'script', 'style', 'head', 'meta', 'link', 'base', 'iframe', 'object', 'embed', 'svg', 'math'}:
            tag.decompose()
        elif tag.name not in allowed_tags:
            tag.unwrap()
        else:
            attrs = {}
            for key, value in tag.attrs.items():
                if key not in allowed_attrs:
                    continue
                if key == 'style':
                    sanitized = _sanitize_inline_style(value)
                    if sanitized:
                        attrs[key] = sanitized
                else:
                    attrs[key] = value
            tag.attrs = attrs
    return str(soup)


def is_test_message_id(message_id):
    return f'.{TEST_MESSAGE_ID_MARKER}@' in str(message_id or '').lower()


def is_test_subject(subject):
    return str(subject or '').strip().upper().startswith(TEST_SUBJECT_PREFIX)
