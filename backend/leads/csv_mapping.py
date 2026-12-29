"""CSV dialect detection and conservative suggestions for lead imports."""

import csv
from difflib import SequenceMatcher
import io
import re

STANDARD_FIELD_ALIASES = {
    'email': ('email', 'work_email', 'email_address'),
    'first_name': ('firstName', 'first_name', 'firstname', 'first name'),
    'last_name': ('lastName', 'last_name', 'lastname', 'last name'),
    'company': ('companyName', 'company', 'company_name', 'organization'),
    'linkedin_url': ('linkedinUrl', 'linkedin_url', 'linkedin', 'linkedin_profile'),
    'phone': ('phone', 'phoneNumber', 'phone_number', 'mobile', 'phone number'),
}

_EXTRA_ALIASES = {
    'email': ('mail address', 'email id', 'work email address', 'business email'),
    'first_name': ('given name', 'forename'),
    'last_name': ('surname', 'family name'),
    'company': ('employer', 'organisation', 'organisation name', 'organization name'),
    'linkedin_url': ('linkedin profile url', 'linkedin link'),
    'phone': ('mobile number', 'telephone', 'contact number'),
}


def normalize_header(value):
    return re.sub(r'[^a-z0-9]', '', (value or '').strip().lower())


_ALIASES = {
    field: {normalize_header(alias) for alias in (*aliases, *_EXTRA_ALIASES[field])}
    for field, aliases in STANDARD_FIELD_ALIASES.items()
}


def read_csv(contents, *, as_dict=False, strict=False):
    contents = contents.lstrip('\ufeff')
    try:
        dialect = csv.Sniffer().sniff(contents[:2048], delimiters=',;\t')
    except csv.Error:
        # A truncated or uneven data row can foil Sniffer. Retry with the header.
        try:
            dialect = csv.Sniffer().sniff(contents[:2048].split('\n', 1)[0], delimiters=',;\t')
        except csv.Error:
            dialect = csv.excel
    stream = io.StringIO(contents, newline='')
    if as_dict:
        return csv.DictReader(stream, dialect=dialect, doublequote=True)
    return csv.reader(stream, dialect=dialect, doublequote=True, strict=strict)


def read_headers(contents):
    headers = next(read_csv(contents, strict=True), [])
    if not headers or not any(header.strip() for header in headers):
        raise ValueError('The CSV must have a header row.')
    if len(headers) > 200 or any(len(header) > 256 for header in headers):
        raise ValueError('Use at most 200 CSV columns with header names no longer than 256 characters.')
    return headers


def has_data_rows(contents):
    """True when the CSV has at least one non-blank row after the header."""
    rows = read_csv(contents, strict=True)
    next(rows, None)  # header row
    return any(any(cell.strip() for cell in row) for row in rows)


def _clear_winner(best, second):
    return (best == 1 and second < 1) or best - second >= 0.08


def suggest_fields(headers):
    suggestions = [None] * len(headers)
    candidates = {}
    for index, header in enumerate(headers):
        key = normalize_header(header)
        if not key:
            continue
        scores = sorted(
            (
                (1.0 if key in aliases else max(
                    SequenceMatcher(None, key, alias).ratio() for alias in aliases
                ), field)
                for field, aliases in _ALIASES.items()
            ),
            reverse=True,
        )
        score, field = scores[0]
        if score >= 0.82 and _clear_winner(score, scores[1][0]):
            candidates.setdefault(field, []).append((score, index))

    for field, matches in candidates.items():
        matches.sort(reverse=True)
        score, index = matches[0]
        # A duplicate or similarly plausible column requires a user decision.
        if len(matches) == 1 or _clear_winner(score, matches[1][0]):
            suggestions[index] = field
    return suggestions


def validate_fields(headers, mapping):
    if not isinstance(mapping, dict) or mapping.get('headers') != headers:
        raise ValueError('The CSV columns have changed. Preview the file again.')
    fields = mapping.get('fields')
    if not isinstance(fields, list) or len(fields) != len(headers):
        raise ValueError('Select one mapping per CSV column.')
    used = set()
    for field in fields:
        if field is None:
            continue
        if not isinstance(field, str) or field not in STANDARD_FIELD_ALIASES:
            raise ValueError('Select a supported lead field.')
        if field in used:
            raise ValueError('Each lead field can be mapped only once.')
        used.add(field)
    if 'email' not in used:
        raise ValueError('Select a CSV column for Email.')
    return fields
