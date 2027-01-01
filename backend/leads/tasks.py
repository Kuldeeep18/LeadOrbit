import csv
import idna
import ipaddress
import json
import re
from urllib.parse import urlparse
from celery import shared_task
from django.conf import settings
from campaigns.ai import _get_gemini_api_key
from campaigns.gemini import generate_text
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_email
from .csv_mapping import STANDARD_FIELD_ALIASES, normalize_header, read_csv
from .models import BlockedDomain, Lead, LeadImportJob, normalize_domain
from tenants.models import Organization
import logging

logger = logging.getLogger(__name__)

MAX_IMPORT_ERROR_LOG = 100
MAX_IMPORT_ERROR_EMAIL_LEN = 254
MAX_IMPORT_ERROR_MSG_LEN = 255
MAX_IMPORT_ERROR_LOG_BYTES = 65536
MAX_LINKEDIN_URL_INPUT_LEN = 2048
HOSTNAME_LABEL_RE = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$')
_LINKEDIN_URL_VALIDATOR = URLValidator(schemes=['http', 'https'])

LEAD_FIELD_MAX_LENGTHS = {
    'email': 254,
    'first_name': 100,
    'last_name': 100,
    'company': 255,
    'linkedin_url': 255,
    'phone': 50,
}


def _sanitize_error_text(value, max_length):
    """Strip control characters and truncate error payload fields to max_length."""
    text = re.sub(r'[\x00-\x1f\x7f]+', ' ', str(value or '')).strip()
    if len(text) <= max_length:
        return text
    if max_length <= 3:
        return text[:max_length]
    return f'{text[:max_length - 3]}...'


def _append_import_error(error_log, row_number, email, error_message, preserve=False):
    entry = {
        'row': row_number,
        'email': _sanitize_error_text(email, MAX_IMPORT_ERROR_EMAIL_LEN),
        'error': _sanitize_error_text(error_message, MAX_IMPORT_ERROR_MSG_LEN),
    }
    # A preserved entry (the malformed-CSV error) must be recorded even
    # when earlier row errors already filled the log: drop the oldest
    # retained entries until both caps admit it, instead of silently
    # losing the reason the import stopped.
    while error_log and (
        len(error_log) >= MAX_IMPORT_ERROR_LOG
        or len(
            json.dumps([*error_log, entry], separators=(',', ':')).encode('utf-8')
        )
        > MAX_IMPORT_ERROR_LOG_BYTES
    ):
        if not preserve:
            return False
        error_log.pop(0)
    if len(error_log) >= MAX_IMPORT_ERROR_LOG:
        return False
    serialized_size = len(
        json.dumps([*error_log, entry], separators=(',', ':')).encode('utf-8')
    )
    if serialized_size > MAX_IMPORT_ERROR_LOG_BYTES:
        return False
    error_log.append(entry)
    return True


def _validate_linkedin_url(url):
    if not url:
        return True
    if not isinstance(url, str) or len(url) > MAX_LINKEDIN_URL_INPUT_LEN:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() not in {'http', 'https'}:
        return False
    if not parsed.netloc or '\\' in parsed.netloc:
        return False
    if parsed.username is not None or parsed.password is not None or '@' in parsed.netloc:
        return False
    host_port = (
        parsed.netloc.rsplit(']', 1)[-1]
        if parsed.netloc.startswith('[')
        else parsed.netloc
    )
    if ':' in host_port and port is None:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    hostname = (parsed.hostname or '').lower()
    if not hostname or len(hostname) > 253:
        return False
    try:
        ipaddress.ip_address(hostname)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False
    if not is_ip_literal:
        try:
            ascii_hostname = idna.encode(hostname).decode('ascii').lower()
        except idna.IDNAError:
            return False
        if len(ascii_hostname) > 253:
            return False
        labels = ascii_hostname.split('.')
        if any(not HOSTNAME_LABEL_RE.match(label) for label in labels):
            return False
    try:
        _LINKEDIN_URL_VALIDATOR(url)
    except ValidationError:
        return False
    return True

def _normalize_custom_variable_key(value):
    return re.sub(r'[^a-z0-9]+', '_', (value or '').strip().lower()).strip('_')


STANDARD_CSV_HEADERS = {
    normalize_header(alias)
    for aliases in STANDARD_FIELD_ALIASES.values()
    for alias in aliases
}


def _normalize_row(row):
    normalized = {}
    for key, value in row.items():
        if key is not None:
            normalized[normalize_header(key)] = (value or '').strip()
    return normalized


def _get_field(row, *keys):
    """Return the first non-empty value found for any of the given key aliases."""
    for key in keys:
        val = row.get(normalize_header(key), '')
        if val:
            return val
    return ''


def _extract_custom_variables(row):
    custom_variables = {}
    for key, value in row.items():
        if key is None or normalize_header(key) in STANDARD_CSV_HEADERS:
            continue
        custom_key = _normalize_custom_variable_key(key)
        if not custom_key:
            continue
        custom_variables[custom_key] = (value or '').strip()
    return custom_variables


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


def _mapped_rows(file_contents, fields):
    reader = read_csv(file_contents)
    headers = next(reader, None)
    if not headers:
        return
    for values in reader:
        if not values:
            continue
        normalized = {}
        custom_variables = {}
        for index, (header, field) in enumerate(zip(headers, fields)):
            value = values[index].strip() if index < len(values) else ''
            if field is not None:
                normalized[normalize_header(field)] = value
            else:
                key = _normalize_custom_variable_key(header)
                if key:
                    custom_variables[key] = value
        yield normalized, custom_variables


def _contains_nul(value):
    if isinstance(value, str):
        return '\x00' in value
    if isinstance(value, dict):
        return any(
            _contains_nul(key) or _contains_nul(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_nul(item) for item in value)
    return False


def _iter_import_rows(rows):
    """Yield import rows, converting a mid-file csv.Error into a sentinel.

    CSV parsing is lazy, so malformed bytes can surface only while iterating.
    Yielding ``(None, error)`` lets the caller record the failure and still
    persist the import job counters instead of aborting the task.
    """
    iterator = iter(rows)
    while True:
        try:
            row = next(iterator)
            # Python's csv module accepts NUL bytes in text input, but they
            # indicate malformed CSV data and must not reach lead records.
            if _contains_nul(row):
                # The parser already returned this row, so its boundaries
                # are known: reject just this row and keep importing the
                # rows after it. Only an actual csv.Error stops iteration,
                # because parser recovery is not guaranteed there.
                yield None, (csv.Error('line contains NUL'), False)
                continue
            yield row
        except StopIteration:
            return
        except csv.Error as exc:
            yield None, (exc, True)
            return


@shared_task
def import_leads_from_csv(file_contents, organization_id, job_id=None, column_mapping=None):
    try:
        org = Organization.objects.get(id=organization_id)
    except (Organization.DoesNotExist, ValidationError, ValueError):
        logger.warning("Organization %s was not found for lead import", organization_id)
        return 'Organization not found'
    job = None
    if job_id:
        try:
            job = LeadImportJob.objects.all_tenants().get(id=job_id, organization=org)
        except (LeadImportJob.DoesNotExist, ValidationError, ValueError):
            logger.warning("Lead import job %s was not found for organization %s", job_id, organization_id)

    leads_created = 0
    leads_updated = 0
    failed_count = 0
    error_log = []
    total_rows = 0
    seen_emails = set()
    csv_error = None
    try:
        if column_mapping is None:
            reader = read_csv(file_contents, as_dict=True)
            email_headers = {normalize_header(alias) for alias in STANDARD_FIELD_ALIASES['email']}
            has_email_header = any(normalize_header(header) in email_headers for header in (reader.fieldnames or []))
            rows = ((_normalize_row(row), _extract_custom_variables(row)) for row in reader)
        else:
            has_email_header = 'email' in column_mapping
            rows = _mapped_rows(file_contents, column_mapping)
    except csv.Error as exc:
        csv_error = exc
        has_email_header = True
        rows = ()

    blocked_domains = {
        _canonical_domain(domain)
        for domain in BlockedDomain.objects.all_tenants().filter(organization=org)
        .values_list('domain', flat=True)
    } - {''}

    if not has_email_header:
        failed_count = 1
        _append_import_error(error_log, 1, '', 'Missing required column: email')
        if job:
            job.total_rows = 0
            job.imported_count = 0
            job.failed_count = failed_count
            job.error_log = error_log
            job.save()
        summary = f"Processed 0 new, 0 updated, {failed_count} failed for organization {org.name}"
        logger.info(summary)
        return summary

    if csv_error is not None:
        total_rows = 1
        failed_count = 1
        _append_import_error(
            error_log, 1, '', f'Malformed CSV: {csv_error}', preserve=True
        )
        logger.warning(
            "Malformed CSV in lead import for organization %s: %s",
            org.id,
            csv_error,
        )

    for row_number, (normalized_row, custom_variables) in enumerate(
        _iter_import_rows(rows), start=2
    ):
        total_rows += 1
        if normalized_row is None:
            failed_count += 1
            csv_exc, is_terminal = custom_variables
            # Only the terminal csv.Error is preserved in a full error
            # log; a rejected NUL row follows the normal cap so it cannot
            # evict earlier validation errors.
            _append_import_error(
                error_log,
                row_number,
                '',
                f'Malformed CSV: {csv_exc}',
                preserve=is_terminal,
            )
            logger.warning(
                "Malformed CSV in lead import for organization %s: %s",
                org.id,
                csv_exc,
            )
            continue

        email = _get_field(normalized_row, *STANDARD_FIELD_ALIASES['email'])
        if not email:
            failed_count += 1
            _append_import_error(error_log, row_number, '', 'Missing email address')
            continue

        try:
            validate_email(email)
        except ValidationError:
            failed_count += 1
            _append_import_error(error_log, row_number, email, 'Invalid email format')
            continue

        if blocked_domains:
            email_domain = _canonical_domain(email.rsplit('@', 1)[1])
            if not email_domain:
                failed_count += 1
                _append_import_error(error_log, row_number, email, 'Invalid email format')
                continue
            domain_parts = email_domain.split('.')
            if any(
                '.'.join(domain_parts[i:]) in blocked_domains
                for i in range(len(domain_parts) - 1)
            ):
                failed_count += 1
                _append_import_error(error_log, row_number, email, 'Blocked domain')
                continue

        # Reject duplicate email addresses within this CSV file.
        email_key = email.strip().lower()
        if email_key in seen_emails:
            failed_count += 1
            _append_import_error(error_log, row_number, email, 'Duplicate email address')
            continue

        seen_emails.add(email_key)

        first_name = _get_field(normalized_row, *STANDARD_FIELD_ALIASES['first_name'])
        last_name = _get_field(normalized_row, *STANDARD_FIELD_ALIASES['last_name'])
        company = _get_field(normalized_row, *STANDARD_FIELD_ALIASES['company'])
        linkedin_url = _get_field(normalized_row, *STANDARD_FIELD_ALIASES['linkedin_url'])
        phone = _get_field(normalized_row, *STANDARD_FIELD_ALIASES['phone'])

        # Normalize phone to E.164 format (add +91 for 10-digit Indian numbers).
        # A value with no digits at all (e.g. a "N/A" placeholder) stays empty
        # so it is stored as None instead of a literal '+'.
        if phone:
            if phone.startswith('+'):
                # Strip separators from an international number, keeping the
                # leading '+' only when digits remain.
                digits = re.sub(r'[^0-9]', '', phone)
                phone = '+' + digits if digits else ''
            else:
                phone = re.sub(r'[^0-9]', '', phone)  # strip non-digits
                if len(phone) == 10:
                    phone = '+91' + phone
                elif len(phone) == 12 and phone.startswith('91'):
                    phone = '+' + phone
                elif phone:
                    phone = '+' + phone  # best-effort prefix

        if not _validate_linkedin_url(linkedin_url):
            failed_count += 1
            _append_import_error(error_log, row_number, email, 'Invalid LinkedIn URL')
            continue

        field_values = {
            'email': email,
            'first_name': first_name,
            'last_name': last_name,
            'company': company,
            'linkedin_url': linkedin_url,
            'phone': phone,
        }
        oversized_fields = [
            name for name, val in field_values.items()
            if val and len(val) > LEAD_FIELD_MAX_LENGTHS[name]
        ]
        if oversized_fields:
            failed_count += 1
            _append_import_error(
                error_log,
                row_number,
                email,
                f"Field exceeds maximum length: {', '.join(oversized_fields)}",
            )
            continue

        try:
            # Create or update the Lead for this organization. Matching is case-insensitive
            # so "John@Acme.com" and "john@acme.com" stay one lead and get one email.
            fields = {
                'first_name': first_name,
                'last_name': last_name,
                'company': company,
                'linkedin_url': linkedin_url or None,
                'phone': phone or None,
                'custom_variables': custom_variables,
            }
            lead = Lead.objects.all_tenants().filter(organization=org, email__iexact=email).first()
            created = lead is None
            if created:
                Lead.objects.all_tenants().create(organization=org, email=email, **fields)
            else:
                for name in ('first_name', 'last_name', 'company', 'linkedin_url', 'phone'):
                    value = fields[name]
                    if value:
                        setattr(lead, name, value)
                existing_custom = lead.custom_variables if isinstance(lead.custom_variables, dict) else {}
                incoming_custom = {key: value for key, value in custom_variables.items() if value}
                lead.custom_variables = {**existing_custom, **incoming_custom}
                lead.save()
        except Exception:
            failed_count += 1
            _append_import_error(error_log, row_number, email, 'Failed to save lead record')
            logger.exception("Failed to import lead row %s for organization %s", row_number, org.id)
            continue

        if created:
            leads_created += 1
        else:
            leads_updated += 1

    if job:
        job.total_rows = total_rows
        job.imported_count = leads_created + leads_updated
        job.failed_count = failed_count
        job.error_log = error_log
        job.save()

    summary = f"Processed {leads_created} new, {leads_updated} updated, {failed_count} failed for organization {org.name}"
    logger.info(summary)
    return summary


# ==============================================================================
# AI-Driven Browser Agent for Automated Lead Generation (Issue #53)
# ==============================================================================

MAX_HTML_CHUNK_CHARS = 24000
CAPTCHA_MARKERS = (
    'captcha',
    'verify you are human',
    'are you a robot',
    'g-recaptcha',
    'h-captcha',
    'cf-turnstile',
)


def _is_allowed_by_robots(url, user_agent='LeadOrbitBot', timeout=5):
    """Check robots.txt for the target URL with a bounded timeout; fail open on errors."""
    import urllib.parse
    import urllib.robotparser
    import requests

    try:
        parsed = urllib.parse.urlparse(url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        resp = requests.get(robots_url, timeout=timeout, headers={'User-Agent': user_agent})
        if resp.status_code in (401, 403):
            return False
        if resp.status_code != 200:
            return True
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(resp.text.splitlines())
        return rp.can_fetch(user_agent, url)
    except Exception:
        return True


def _build_source_urls(query, sources):
    """Build directory search URLs for the requested sources."""
    import urllib.parse

    encoded = urllib.parse.quote_plus(query)
    selected = sources or ['yellowpages', 'web_search']
    urls = []
    for source in selected:
        if source == 'google_maps':
            urls.append(('google_maps', f"https://www.google.com/maps/search/{encoded}"))
        elif source == 'yellowpages':
            urls.append(('yellowpages', f"https://www.yellowpages.com/search?search_terms={encoded}"))
        elif source == 'web_search':
            urls.append(('web_search', f"https://html.duckduckgo.com/html/?q={encoded}"))
    return urls


class ScrapeConfigurationError(RuntimeError):
    """Configuration errors safe to display to the workspace."""


SCRAPE_FAILED_MESSAGE = 'Lead scraping failed unexpectedly. Please try again later.'


def require_scrape_gemini_key(organization=None):
    if not getattr(organization, 'enable_ai_personalization', True):
        raise ScrapeConfigurationError('AI personalization is disabled for this workspace.')
    key = _get_gemini_api_key(organization)
    if not key:
        raise ScrapeConfigurationError(
            'Configure a Gemini API key in Workspace Settings or set GEMINI_API_KEY on the server.'
        )
    return key


def _extract_leads_with_gemini(html_content, query, organization=None):
    """Extract structured contacts using the requesting workspace's credentials."""
    import json

    api_key = require_scrape_gemini_key(organization)
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_content, 'html.parser')
    for tag in soup(['script', 'style', 'noscript', 'svg']):
        tag.decompose()
    cleaned_text = soup.get_text(separator=' ', strip=True)[:MAX_HTML_CHUNK_CHARS]
    if not cleaned_text:
        return []

    prompt = (
        f"Extract business/contact leads matching the query '{query}' from the following "
        "directory page text. Return ONLY a JSON array of objects, each with keys: "
        "first_name, last_name, email, company, phone, linkedin_url. "
        "Skip entries without a valid email address. Use empty string for missing fields.\n\n"
        f"{cleaned_text}"
    )
    try:
        raw_text = generate_text(api_key, settings.GEMINI_MODEL, prompt, json_response=True, allow_blank=True) or '[]'
    except Exception:
        # Provider errors can contain credentials and are persisted in job history.
        raise RuntimeError('Gemini lead extraction failed. Check the workspace AI configuration.') from None
    if not raw_text.strip():
        return []
    try:
        parsed = json.loads(raw_text)
    except (json.JSONDecodeError, TypeError, ValueError):
        logger.warning("Gemini lead extraction returned invalid JSON; returning empty lead list.")
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _fetch_page_html(url):
    """Fetch rendered HTML using headless Playwright with polite timeout."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                user_agent=(
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                    'AppleWebKit/537.36 (KHTML, like Gecko) '
                    'Chrome/124.0.0.0 Safari/537.36'
                )
            )
            page = context.new_page()
            page.goto(url, wait_until='domcontentloaded', timeout=25000)
            page.wait_for_timeout(1500)
            return page.content()
        finally:
            browser.close()


@shared_task(bind=True)
def scrape_leads_task(self, job_id):
    """
    Background Celery task that navigates directory sites via Playwright,
    extracts structured leads with Gemini, deduplicates per organization,
    and bulk-inserts new Lead records.
    """
    import logging
    import random
    import time
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email
    from django.utils import timezone
    from .models import BlockedDomain, Lead, LeadScrapeJob, capitalize_name, normalize_domain

    task_logger = logging.getLogger(__name__)
    job = LeadScrapeJob.objects.all_tenants().select_related('organization').get(id=job_id)
    job.status = 'RUNNING'
    job.started_at = timezone.now()
    job.progress_message = 'Starting browser agent...'
    job.save(update_fields=['status', 'started_at', 'progress_message'])

    try:
        # Credentials may have been removed while this job waited in the queue.
        require_scrape_gemini_key(job.organization)
        target_urls = _build_source_urls(job.query, job.sources)
        existing_emails = set(
            Lead.objects.all_tenants().filter(organization=job.organization)
            .values_list('email', flat=True)
        )
        existing_emails = {e.lower() for e in existing_emails if e}
        blocked_domains = {
            normalize_domain(domain)
            for domain in BlockedDomain.objects.all_tenants().filter(organization=job.organization)
            .values_list('domain', flat=True)
        }

        new_leads = []
        seen_in_job = set()

        for idx, (source_name, url) in enumerate(target_urls, start=1):
            if len(new_leads) >= job.limit:
                break

            job.progress_message = (
                f"Scraping {source_name} (source {idx}/{len(target_urls)})... "
                f"{len(new_leads)} leads found so far"
            )
            job.leads_found = len(new_leads)
            job.save(update_fields=['progress_message', 'leads_found'])

            if not _is_allowed_by_robots(url):
                task_logger.info(f"Skipping {url} due to robots.txt")
                continue

            try:
                html = _fetch_page_html(url)
            except Exception as nav_err:
                task_logger.warning(f"Navigation failed for {url}: {nav_err}")
                continue

            lower_html = html.lower()
            if any(marker in lower_html for marker in CAPTCHA_MARKERS):
                task_logger.warning(f"CAPTCHA/anti-bot challenge detected on {source_name}; skipping.")
                continue

            extracted = _extract_leads_with_gemini(html, job.query, organization=job.organization)
            for item in extracted:
                if len(new_leads) >= job.limit:
                    break
                email = str(item.get('email') or '').strip().lower()[:254]
                if not email:
                    continue
                try:
                    validate_email(email)
                except ValidationError:
                    continue
                if email in existing_emails or email in seen_in_job:
                    continue

                if blocked_domains:
                    domain_parts = normalize_domain(email.rsplit('@', 1)[1]).split('.')
                    candidates = ['.'.join(domain_parts[i:]) for i in range(len(domain_parts) - 1)] if len(domain_parts) >= 2 else []
                    if any(c in blocked_domains for c in candidates):
                        continue

                raw_linkedin = str(item.get('linkedin_url') or '').strip()
                linkedin_url = (
                    raw_linkedin[:255]
                    if raw_linkedin and _validate_linkedin_url(raw_linkedin)
                    else None
                )

                raw_first = str(item.get('first_name') or '').strip()
                raw_last = str(item.get('last_name') or '').strip()
                first_name = (
                    capitalize_name(raw_first)
                    if raw_first and raw_first == raw_first.lower()
                    else raw_first
                )[:100]
                last_name = (
                    capitalize_name(raw_last)
                    if raw_last and raw_last == raw_last.lower()
                    else raw_last
                )[:100]

                seen_in_job.add(email)
                new_leads.append(
                    Lead(
                        organization=job.organization,
                        first_name=first_name,
                        last_name=last_name,
                        email=email,
                        company=str(item.get('company') or '').strip()[:255],
                        phone=str(item.get('phone') or '').strip()[:50],
                        linkedin_url=linkedin_url,
                    )
                )

            if idx < len(target_urls) and len(new_leads) < job.limit:
                time.sleep(random.uniform(2.0, 5.0))

        if new_leads:
            Lead.objects.all_tenants().bulk_create(new_leads, ignore_conflicts=True)

        job.status = 'COMPLETED'
        job.leads_found = len(new_leads)
        job.progress_message = f"Completed: {len(new_leads)} new leads added."
        job.completed_at = timezone.now()
        job.save(update_fields=['status', 'leads_found', 'progress_message', 'completed_at'])
        return len(new_leads)

    except Exception as exc:
        task_logger.exception(f"LeadScrapeJob {job_id} failed: {exc}")
        job.status = 'FAILED'
        # The workspace can read error_message; full details stay in the server log.
        job.error_message = (
            str(exc) if isinstance(exc, ScrapeConfigurationError) else SCRAPE_FAILED_MESSAGE
        )
        job.progress_message = 'Scraping failed.'
        job.completed_at = timezone.now()
        job.save(update_fields=['status', 'error_message', 'progress_message', 'completed_at'])
        raise
