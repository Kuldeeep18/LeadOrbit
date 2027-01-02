import re

import idna

from .models import BlockedDomain, normalize_domain


def _canonical_domain(value):
    """Normalize a domain and convert internationalized labels to IDNA ASCII."""
    domain = (value or '').strip()
    if domain.startswith('[') and domain.endswith(']'):
        return domain.lower()
    domain = normalize_domain(domain)
    try:
        # DNS permits hyphens in positions 3 and 4 of ordinary ASCII
        # labels. Always validate xn-- labels as punycode through IDNA.
        labels = []
        for label in idna.uts46_remap(domain).split('.'):
            if (label[2:4] == '--' and not label.startswith('xn--')
                    and re.fullmatch(r'[a-z0-9][a-z0-9-]{2,61}[a-z0-9]', label)):
                labels.append(label)
            else:
                labels.append(idna.alabel(label).decode('ascii'))
        canonical = '.'.join(labels)
        return canonical if len(canonical) <= 253 else ''
    except idna.IDNAError:
        return ''


def load_blocked_domains(organization):
    """Fetch one organization's blocklist once per request or batch."""
    domains = BlockedDomain.objects.all_tenants().filter(
        organization=organization
    ).values_list('domain', flat=True)
    return {_canonical_domain(domain) for domain in domains} - {''}


def email_domain_error(email, blocked_domains):
    """Check a syntactically valid email against a preloaded blocklist."""
    if not blocked_domains:
        return None
    raw_email = (email or '').strip() if isinstance(email, str) else ''
    if '@' not in raw_email:
        return 'Invalid email format'
    domain = _canonical_domain(raw_email.rsplit('@', 1)[1])
    if not domain:
        return 'Invalid email format'
    labels = domain.split('.')
    if any('.'.join(labels[i:]) in blocked_domains for i in range(len(labels) - 1)):
        return 'Blocked domain'
    return None
