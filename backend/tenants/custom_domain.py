import ipaddress
import re

import dns.exception
import dns.resolver
from django.conf import settings

_HOSTNAME_LABEL_RE = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$')
_DISALLOWED_SUFFIXES = ('.localhost', '.local', '.internal', '.arpa')


class CustomDomainValidationError(ValueError):
    """Raised when a custom tracking domain fails syntax or DNS validation."""


def normalize_tracking_domain(raw_domain):
    """Normalize and strictly validate a custom tracking hostname."""
    if raw_domain is None:
        raise CustomDomainValidationError('Custom tracking domain cannot be empty.')

    domain = str(raw_domain).strip().lower().rstrip('.')
    if not domain:
        raise CustomDomainValidationError('Custom tracking domain cannot be empty.')

    if any(token in domain for token in ('://', '/', '?', '#', '@', ':', ' ')):
        raise CustomDomainValidationError(
            'Enter a bare hostname without scheme, port, credentials, or path (e.g. track.company.com).'
        )

    if len(domain) > 253:
        raise CustomDomainValidationError('Hostname exceeds maximum length of 253 characters.')

    try:
        ipaddress.ip_address(domain)
    except ValueError:
        pass
    else:
        raise CustomDomainValidationError('IP addresses cannot be used as a custom tracking domain.')

    if domain == 'localhost' or domain.endswith(_DISALLOWED_SUFFIXES):
        raise CustomDomainValidationError('Local or internal hostnames cannot be used.')

    labels = domain.split('.')
    if len(labels) < 2 or any(not _HOSTNAME_LABEL_RE.match(label) for label in labels):
        raise CustomDomainValidationError('Enter a valid fully qualified domain name (e.g. track.company.com).')

    return domain


def verify_cname_record(domain, expected_target=None, timeout=3.0, lifetime=5.0):
    """
    Verify that `domain` has a single CNAME record pointing to `expected_target`.
    Returns the normalized CNAME target on success or raises CustomDomainValidationError.
    """
    normalized_domain = normalize_tracking_domain(domain)
    target = (
        expected_target
        if expected_target is not None
        else getattr(settings, 'TRACKING_CNAME_TARGET', '')
    )
    normalized_target = str(target or '').strip().lower().rstrip('.')
    if not normalized_target:
        raise CustomDomainValidationError(
            'Tracking CNAME target is not configured on this server (TRACKING_CNAME_TARGET).'
        )

    resolver = dns.resolver.Resolver()
    resolver.timeout = float(timeout)
    resolver.lifetime = float(lifetime)

    try:
        answers = resolver.resolve(normalized_domain, 'CNAME')
    except dns.resolver.NXDOMAIN as exc:
        raise CustomDomainValidationError(
            f'Domain {normalized_domain} does not exist (NXDOMAIN).'
        ) from exc
    except dns.resolver.NoAnswer as exc:
        raise CustomDomainValidationError(
            f'No CNAME record found for {normalized_domain}. A/AAAA records cannot substitute for a CNAME.'
        ) from exc
    except dns.resolver.NoNameservers as exc:
        raise CustomDomainValidationError(
            f'No reachable nameservers could answer the CNAME query for {normalized_domain}.'
        ) from exc
    except dns.exception.Timeout as exc:
        raise CustomDomainValidationError(
            f'DNS lookup timed out while verifying {normalized_domain}.'
        ) from exc
    except dns.exception.DNSException as exc:
        raise CustomDomainValidationError(
            f'DNS verification failed for {normalized_domain}: {exc}'
        ) from exc

    records = list(answers)
    if len(records) != 1:
        raise CustomDomainValidationError(
            f'Expected exactly one CNAME record for {normalized_domain}, found {len(records)}.'
        )

    actual_target = str(records[0].target).strip().lower().rstrip('.')
    if not actual_target or actual_target != normalized_target:
        raise CustomDomainValidationError(
            f'CNAME for {normalized_domain} points to "{actual_target or "<empty>"}", '
            f'expected "{normalized_target}".'
        )

    return actual_target
