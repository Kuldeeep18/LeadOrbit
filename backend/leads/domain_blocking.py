import idna

from .models import BlockedDomain, normalize_domain


def _canonical_domain(value):
    """Normalize a domain and convert internationalized labels to IDNA ASCII."""
    domain = (value or '').strip()
    if domain.startswith('[') and domain.endswith(']'):
        return domain.lower()
    domain = normalize_domain(domain)
    try:
        return idna.encode(domain, uts46=True, transitional=False).decode('ascii')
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
    domain = _canonical_domain(email.rsplit('@', 1)[1])
    if not domain:
        return 'Invalid email format'
    labels = domain.split('.')
    if any('.'.join(labels[i:]) in blocked_domains for i in range(len(labels) - 1)):
        return 'Blocked domain'
    return None
