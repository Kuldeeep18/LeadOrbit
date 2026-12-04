import csv
import io
import re
from celery import shared_task
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from .models import Lead
from .models import LeadImportJob
from tenants.models import Organization
import logging
from datetime import datetime
from dateutil import parser

logger = logging.getLogger(__name__)

STANDARD_FIELD_ALIASES = {
    'email': ('email', 'work_email', 'email_address'),
    'first_name': ('firstName', 'first_name', 'firstname', 'first name'),
    'last_name': ('lastName', 'last_name', 'lastname', 'last name'),
    'company': ('companyName', 'company', 'company_name', 'organization'),
    'linkedin_url': ('linkedinUrl', 'linkedin_url', 'linkedin', 'linkedin_profile'),
    'phone': ('phone', 'phoneNumber', 'phone_number', 'mobile', 'phone number'),
}


def _normalize_key(value):
    return re.sub(r'[^a-z0-9]', '', (value or '').strip().lower())


def _normalize_custom_variable_key(value):
    return re.sub(r'[^a-z0-9]+', '_', (value or '').strip().lower()).strip('_')


STANDARD_CSV_HEADERS = {
    _normalize_key(alias)
    for aliases in STANDARD_FIELD_ALIASES.values()
    for alias in aliases
}


def _normalize_row(row):
    normalized = {}
    for key, value in row.items():
        normalized[_normalize_key(key)] = (value or '').strip()
    return normalized


def _get_field(row, *keys):
    """Return the first non-empty value found for any of the given key aliases."""
    for key in keys:
        val = row.get(_normalize_key(key), '')
        if val:
            return val
    return ''


def _extract_custom_variables(row):
    custom_variables = {}

    for key, value in row.items():
        if _normalize_key(key) in STANDARD_CSV_HEADERS:
            continue

        custom_key = _normalize_custom_variable_key(key)
        if not custom_key:
            continue

        clean_value = (value or "").strip()

        # Parse only fields that appear to represent dates
        if "date" in custom_key:
            parsed_value = _parse_date_value(clean_value)
            custom_variables[custom_key] = parsed_value
        else:
            custom_variables[custom_key] = clean_value

    return custom_variables

def _parse_date_value(value):
    if not value:
        return value

    
    try:
        return datetime.fromisoformat(value).date().isoformat()
    except (ValueError, TypeError):
        pass

    
    try:
        return parser.parse(value, dayfirst=True).date().isoformat()
    except (ValueError, TypeError):
        pass

   
    try:
        return parser.parse(value, yearfirst=True).date().isoformat()
    except (ValueError, TypeError):
        pass

    logger.warning("Unable to parse date value '%s'", value)
    return value

@shared_task
def import_leads_from_csv(file_contents, organization_id, job_id=None):
    org = Organization.objects.get(id=organization_id)
    job = None
    if job_id:
        try:
            job = LeadImportJob.objects.get(id=job_id, organization=org)
        except LeadImportJob.DoesNotExist:
            logger.warning("Lead import job %s was not found for organization %s", job_id, organization_id)

    # Parse the CSV contents
    file_contents = file_contents.lstrip('\ufeff')
    stream = io.StringIO(file_contents)
    sample = file_contents[:2048]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=',;\t')
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(stream, dialect=dialect)

    email_headers = {
        _normalize_key('email'),
        _normalize_key('work_email'),
        _normalize_key('email_address'),
    }
    headers = {
        _normalize_key(header)
        for header in (reader.fieldnames or [])
    }
    has_email_header = bool(headers & email_headers)

    leads_created = 0
    leads_updated = 0
    failed_count = 0
    error_log = []
    total_rows = 0
    seen_emails = set()

    for row_number, row in enumerate(reader, start=2):
        total_rows += 1
        normalized_row = _normalize_row(row)

        if not has_email_header:
            failed_count += 1
            error_log.append({
                'row': row_number,
                'email': '',
                'error': 'Missing required column: email',
                'data': normalized_row,
            })
            continue
        email = _get_field(normalized_row, 'email', 'work_email', 'email_address')
        if not email:
            failed_count += 1
            error_log.append({
                'row': row_number,
                'email': '',
                'error': 'Missing email address',
                'data': normalized_row,
            })
            continue

        try:
            validate_email(email)
        except ValidationError:
            failed_count += 1
            error_log.append({
                'row': row_number,
                'email': email,
                'error': 'Invalid email format',
                'data': normalized_row,
            })
            continue

        # Reject duplicate email addresses within this CSV file.
        email_key = email.strip().lower()
        if email_key in seen_emails:
            failed_count += 1
            error_log.append({
                'row': row_number,
                'email': email,
                'error': 'Duplicate email address',
                'data': normalized_row,
            })
            continue

        seen_emails.add(email_key)

        # Flexible aliases for common exports (Lemlist, HubSpot, custom CSVs)
        first_name = _get_field(normalized_row, 'firstName', 'first_name', 'firstname', 'first name')
        last_name = _get_field(normalized_row, 'lastName', 'last_name', 'lastname', 'last name')
        company = _get_field(normalized_row, 'companyName', 'company', 'company_name', 'organization')
        linkedin_url = _get_field(normalized_row, 'linkedinUrl', 'linkedin_url', 'linkedin', 'linkedin_profile')
        phone = _get_field(normalized_row, 'phone', 'phoneNumber', 'phone_number', 'mobile', 'phone number')
        custom_variables = _extract_custom_variables(row)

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
            lead = Lead.objects.filter(organization=org, email__iexact=email).first()
            created = lead is None
            if created:
                Lead.objects.create(organization=org, email=email, **fields)
            else:
                for name, value in fields.items():
                    setattr(lead, name, value)
                lead.save()
        except Exception as exc:
            failed_count += 1
            error_log.append({
                'row': row_number,
                'email': email,
                'error': str(exc),
                'data': normalized_row,
            })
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


def _is_allowed_by_robots(url, user_agent='LeadOrbitBot'):
    """Check robots.txt for the target URL; fail open on network errors."""
    import urllib.parse
    import urllib.robotparser

    try:
        parsed = urllib.parse.urlparse(url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(robots_url)
        rp.read()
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


def _extract_leads_with_gemini(html_content, query):
    """Use Gemini 2.0 Flash structured output to extract lead records from raw HTML."""
    import json
    import os
    from bs4 import BeautifulSoup

    api_key = os.getenv('GEMINI_API_KEY', '').strip()
    if not api_key:
        raise RuntimeError('GEMINI_API_KEY is not configured for AI lead extraction.')

    soup = BeautifulSoup(html_content, 'html.parser')
    for tag in soup(['script', 'style', 'noscript', 'svg']):
        tag.decompose()
    cleaned_text = soup.get_text(separator=' ', strip=True)[:MAX_HTML_CHUNK_CHARS]
    if not cleaned_text:
        return []

    import google.generativeai as genai

    genai.configure(api_key=api_key)
    model = genai.GenerativeModel('gemini-2.0-flash')
    prompt = (
        f"Extract business/contact leads matching the query '{query}' from the following "
        "directory page text. Return ONLY a JSON array of objects, each with keys: "
        "first_name, last_name, email, company, phone, linkedin_url. "
        "Skip entries without a valid email address. Use empty string for missing fields.\n\n"
        f"{cleaned_text}"
    )
    response = model.generate_content(
        prompt,
        generation_config={'response_mime_type': 'application/json'},
    )
    raw_text = getattr(response, 'text', '') or '[]'
    parsed = json.loads(raw_text)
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
    from django.utils import timezone
    from .models import Lead, LeadScrapeJob

    task_logger = logging.getLogger(__name__)
    job = LeadScrapeJob.objects.select_related('organization').get(id=job_id)
    job.status = 'RUNNING'
    job.started_at = timezone.now()
    job.progress_message = 'Starting browser agent...'
    job.save(update_fields=['status', 'started_at', 'progress_message'])

    try:
        target_urls = _build_source_urls(job.query, job.sources)
        existing_emails = set(
            Lead.objects.filter(organization=job.organization)
            .values_list('email', flat=True)
        )
        existing_emails = {e.lower() for e in existing_emails if e}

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

            extracted = _extract_leads_with_gemini(html, job.query)
            for item in extracted:
                if len(new_leads) >= job.limit:
                    break
                email = str(item.get('email') or '').strip().lower()
                if not email or '@' not in email:
                    continue
                if email in existing_emails or email in seen_in_job:
                    continue

                seen_in_job.add(email)
                new_leads.append(
                    Lead(
                        organization=job.organization,
                        first_name=str(item.get('first_name') or '')[:100],
                        last_name=str(item.get('last_name') or '')[:100],
                        email=email[:254],
                        company=str(item.get('company') or '')[:150],
                        phone=str(item.get('phone') or '')[:30],
                        linkedin_url=str(item.get('linkedin_url') or '')[:500] or None,
                    )
                )

            if idx < len(target_urls) and len(new_leads) < job.limit:
                time.sleep(random.uniform(2.0, 5.0))

        if new_leads:
            Lead.objects.bulk_create(new_leads, ignore_conflicts=True)

        job.status = 'COMPLETED'
        job.leads_found = len(new_leads)
        job.progress_message = f"Completed: {len(new_leads)} new leads added."
        job.completed_at = timezone.now()
        job.save(update_fields=['status', 'leads_found', 'progress_message', 'completed_at'])
        return len(new_leads)

    except Exception as exc:
        task_logger.exception(f"LeadScrapeJob {job_id} failed: {exc}")
        job.status = 'FAILED'
        job.error_message = str(exc)
        job.progress_message = 'Scraping failed.'
        job.completed_at = timezone.now()
        job.save(update_fields=['status', 'error_message', 'progress_message', 'completed_at'])
        raise
