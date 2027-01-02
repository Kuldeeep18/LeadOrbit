from datetime import timedelta
import csv
import io
import json
import uuid
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from leads.csv_mapping import suggest_fields
from leads.models import BlockedDomain, Lead, Tag, LeadTag, LeadImportJob
from leads.tasks import import_leads_from_csv
from tenants.models import Organization
from users.models import User


# ── Helpers ────────────────────────────────────────────────────────────────────

def _make_user(org, email='user@example.com', password='StrongPass123!'):
    return User.objects.create_user(
        email=email,
        password=password,
        organization=org,
        role=User.ROLE_ADMIN,
    )


def _make_lead(org, email, **kwargs):
    return Lead.objects.create(organization=org, email=email, **kwargs)


def _make_tag(org, name, color='#6366f1'):
    return Tag.objects.create(organization=org, name=name, color=color)


# ── Existing tests (preserved) ─────────────────────────────────────────────────

class LeadImportTests(APITestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name='Import Org')

    def _make_job(self, filename, organization=None):
        return LeadImportJob.objects.create(
            organization=organization or self.organization,
            filename=filename,
        )

    def _block_domain(self, domain='blocked.example.com', organization=None):
        return BlockedDomain.objects.create(
            organization=organization or self.organization,
            domain=domain,
        )

    def test_import_handles_bom_spaces_and_semicolon_delimiter(self):
        csv_data = (
            "\ufeffEmail Address;First Name;Last Name;Company Name;LinkedIn Url;Phone Number\n"
            "alice@example.com;Alice;Smith;Acme;https://linkedin.com/in/alice;+123456789\n"
        )

        import_leads_from_csv(csv_data, str(self.organization.id))

        lead = Lead.objects.get(organization=self.organization, email='alice@example.com')
        self.assertEqual(lead.first_name, 'Alice')
        self.assertEqual(lead.last_name, 'Smith')
        self.assertEqual(lead.company, 'Acme')
        self.assertEqual(lead.linkedin_url, 'https://linkedin.com/in/alice')
        self.assertEqual(lead.phone, '+123456789')

    def test_import_preserves_escaped_quotes_after_dialect_sample(self):
        for mapping in (None, ['email', 'company', 'first_name']):
            with self.subTest(mapping=mapping):
                email = 'mapped@example.com' if mapping else 'auto@example.com'
                data = 'email,company,first_name\n'
                data += ''.join(f'u{i}@example.org,Acme,Sam\n' for i in range(100))
                data += f'{email},"The ""Hello"", Company",Rae\n'

                import_leads_from_csv(data, str(self.organization.id), column_mapping=mapping)

                lead = Lead.objects.get(organization=self.organization, email=email)
                self.assertEqual(lead.company, 'The "Hello", Company')
                self.assertEqual(lead.first_name, 'Rae')

    def test_import_stores_non_standard_headers_as_custom_variables(self):
        csv_data = (
            "email,first_name,Industry,Meeting Time,Lead Source\n"
            "bob@example.com,Bob,SaaS,10:30 AM,Referral\n"
        )

        import_leads_from_csv(csv_data, str(self.organization.id))

        lead = Lead.objects.get(organization=self.organization, email='bob@example.com')
        self.assertEqual(
            lead.custom_variables,
            {
                'industry': 'SaaS',
                'meeting_time': '10:30 AM',
                'lead_source': 'Referral',
            },
        )

    def test_import_records_validation_errors_in_history_job(self):
        job = LeadImportJob.objects.create(
            organization=self.organization,
            filename='audited-import.csv',
        )
        csv_data = (
            "email,first_name,Industry\n"
            "valid@example.com,Valid,SaaS\n"
            "invalid-email,Bad,Ops\n"
            ",Missing,Ops\n"
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        job.refresh_from_db()
        self.assertEqual(job.total_rows, 3)
        self.assertEqual(job.imported_count, 1)
        self.assertEqual(job.failed_count, 2)
        self.assertEqual(len(job.error_log), 2)
        self.assertTrue(Lead.objects.filter(organization=self.organization, email='valid@example.com').exists())
        self.assertEqual(job.error_log[0]['error'], 'Invalid email format')
        self.assertEqual(job.error_log[1]['error'], 'Missing email address')

    def test_import_placeholder_phone_is_not_saved_as_plus(self):
        csv_data = (
            "email,first_name,phone\n"
            "na@example.com,NoPhone,N/A\n"
            "dashes@example.com,Dashes,---\n"
            "unknown@example.com,Unknown,unknown\n"
        )
        import_leads_from_csv(csv_data, str(self.organization.id))
        for email in ('na@example.com', 'dashes@example.com', 'unknown@example.com'):
            lead = Lead.objects.get(organization=self.organization, email=email)
            self.assertIsNone(lead.phone)

    def test_import_ten_digit_phone_gets_india_prefix(self):
        csv_data = (
            "email,first_name,phone\n"
            "ten@example.com,Ten,9876543210\n"
        )
        import_leads_from_csv(csv_data, str(self.organization.id))
        lead = Lead.objects.get(organization=self.organization, email='ten@example.com')
        self.assertEqual(lead.phone, '+919876543210')

    def test_import_international_phone_is_normalized(self):
        csv_data = (
            "email,first_name,phone\n"
            "intl@example.com,Intl,+1 (555) 123-4567\n"
        )
        import_leads_from_csv(csv_data, str(self.organization.id))
        lead = Lead.objects.get(organization=self.organization, email='intl@example.com')
        self.assertEqual(lead.phone, '+15551234567')

    def test_reimport_preserves_omitted_and_blank_fields_and_updates_non_empty_fields(self):
        lead = _make_lead(
            self.organization,
            'reimport@example.com',
            first_name='Original',
            last_name='Person',
            company='Old Co',
            phone='+15551234567',
            linkedin_url='https://linkedin.com/in/original',
            custom_variables={'industry': 'Old'},
        )
        csv_data = (
            'email,first_name,last_name,company\n'
            'REIMPORT@Example.com,Updated,,New Co\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id))

        lead.refresh_from_db()
        self.assertEqual(lead.first_name, 'Updated')
        self.assertEqual(lead.last_name, 'Person')
        self.assertEqual(lead.company, 'New Co')
        self.assertEqual(lead.phone, '+15551234567')
        self.assertEqual(lead.linkedin_url, 'https://linkedin.com/in/original')
        self.assertEqual(Lead.objects.filter(organization=self.organization).count(), 1)

    def test_reimport_merges_custom_variables_and_ignores_blank_values(self):
        lead = _make_lead(
            self.organization,
            'merge@example.com',
            custom_variables={
                'industry': 'Old',
                'tier': 'gold',
                'notes': 'keep me',
                'absent_key': 'still here',
            },
        )
        csv_data = (
            'email,Industry,Tier,Notes,Region,Lead Source,Priority\n'
            'merge@example.com,Fintech,   ,,EMEA,Referral,0\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id))

        lead.refresh_from_db()
        self.assertEqual(
            lead.custom_variables,
            {
                'industry': 'Fintech',
                'tier': 'gold',
                'notes': 'keep me',
                'absent_key': 'still here',
                'region': 'EMEA',
                'lead_source': 'Referral',
                'priority': '0',
            },
        )

    def test_import_rejects_exact_blocked_domain(self):
        blocked = self._block_domain()
        # Simulate a legacy row created before model normalization.
        BlockedDomain.objects.filter(pk=blocked.pk).update(domain='BLOCKED.Example.COM')
        job = self._make_job('blocked-exact.csv')
        csv_data = (
            'email,first_name\n'
            'user@BLOCKED.example.com,Blocked\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        self.assertFalse(
            Lead.objects.filter(
                organization=self.organization,
                email__iexact='user@blocked.example.com',
            ).exists()
        )
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 1)
        self.assertEqual(job.imported_count, 0)
        self.assertEqual(job.failed_count, 1)
        self.assertEqual(len(job.error_log), 1)
        self.assertEqual(job.error_log[0]['email'], 'user@BLOCKED.example.com')
        self.assertEqual(job.error_log[0]['error'], 'Blocked domain')

    def test_import_rejects_blocked_subdomains(self):
        self._block_domain()
        job = self._make_job('blocked-subdomains.csv')
        csv_data = (
            'email,first_name\n'
            'user@mail.blocked.example.com,Sub\n'
            'user@deep.nested.blocked.example.com,Nested\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        self.assertEqual(Lead.objects.filter(organization=self.organization).count(), 0)
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 2)
        self.assertEqual(job.imported_count, 0)
        self.assertEqual(job.failed_count, 2)
        self.assertEqual([entry['error'] for entry in job.error_log], ['Blocked domain', 'Blocked domain'])

    def test_blocked_punycode_domain_rejects_unicode_email_domain(self):
        self._block_domain('xn--bcher-kva.de')
        job = self._make_job('blocked-punycode-unicode.csv')
        csv_data = (
            'email,first_name\n'
            'user@bücher.de,Unicode\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        self.assertFalse(
            Lead.objects.filter(organization=self.organization, email__iexact='user@bücher.de').exists()
        )
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 1)
        self.assertEqual(job.imported_count, 0)
        self.assertEqual(job.failed_count, 1)
        self.assertEqual(len(job.error_log), 1)
        self.assertEqual(job.error_log[0]['email'], 'user@bücher.de')
        self.assertEqual(job.error_log[0]['error'], 'Blocked domain')

    def test_blocked_punycode_domain_rejects_unicode_subdomains(self):
        self._block_domain('xn--bcher-kva.de')
        job = self._make_job('blocked-punycode-unicode-subdomains.csv')
        csv_data = (
            'email,first_name\n'
            'user@mail.bücher.de,Sub\n'
            'user@deep.nested.bücher.de,Nested\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        self.assertEqual(Lead.objects.filter(organization=self.organization).count(), 0)
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 2)
        self.assertEqual(job.imported_count, 0)
        self.assertEqual(job.failed_count, 2)
        self.assertEqual([entry['error'] for entry in job.error_log], ['Blocked domain', 'Blocked domain'])

    def test_unicode_and_punycode_domains_block_consistently_and_allow_unrelated_domains(self):
        self._block_domain('xn--bcher-kva.de')
        job = self._make_job('blocked-punycode-consistency.csv')
        csv_data = (
            'email,first_name\n'
            'unicode@bücher.de,Unicode\n'
            'punycode@xn--bcher-kva.de,Punycode\n'
            'unicode-sub@shop.bücher.de,Unicode Sub\n'
            'punycode-sub@shop.xn--bcher-kva.de,Punycode Sub\n'
            'unicode-boundary@notbücher.de,Unicode Boundary\n'
            'ascii-boundary@notxn--bcher-kva.de,Ascii Boundary\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        allowed = Lead.objects.filter(organization=self.organization).order_by('email')
        self.assertEqual(
            list(allowed.values_list('email', 'first_name')),
            [
                ('ascii-boundary@notxn--bcher-kva.de', 'Ascii Boundary'),
                ('unicode-boundary@notbücher.de', 'Unicode Boundary'),
            ],
        )
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 6)
        self.assertEqual(job.imported_count, 2)
        self.assertEqual(job.failed_count, 4)
        self.assertEqual(
            [entry['email'] for entry in job.error_log],
            [
                'unicode@bücher.de',
                'punycode@xn--bcher-kva.de',
                'unicode-sub@shop.bücher.de',
                'punycode-sub@shop.xn--bcher-kva.de',
            ],
        )
        self.assertEqual([entry['error'] for entry in job.error_log], ['Blocked domain'] * 4)

    def test_import_handles_missing_organization_gracefully(self):
        result = import_leads_from_csv('email,first_name\na@example.com,A\n', str(uuid.uuid4()))
        self.assertEqual(result, 'Organization not found')
        self.assertEqual(
            import_leads_from_csv('email,first_name\na@example.com,A\n', 'not-a-uuid'),
            'Organization not found',
        )

    def test_import_fails_fast_and_bounds_error_log_on_missing_email_header(self):
        job = self._make_job('missing-email-header.csv')
        rows = '\n'.join(f'Alice{i},Smith{i},Acme' for i in range(150))
        csv_data = f'first_name,last_name,company\n{rows}\n'

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        job.refresh_from_db()
        self.assertEqual(job.total_rows, 0)
        self.assertEqual(job.imported_count, 0)
        self.assertEqual(job.failed_count, 1)
        self.assertEqual(len(job.error_log), 1)
        self.assertEqual(job.error_log[0]['error'], 'Missing required column: email')
        self.assertNotIn('data', job.error_log[0])

    def test_import_records_mid_file_nul_byte_without_losing_job_counts(self):
        for mapping in (None, ['email', 'first_name']):
            with self.subTest(mapping=mapping):
                suffix = 'mapped' if mapping else 'auto'
                job = self._make_job(f'nul-byte-{suffix}.csv')
                csv_data = (
                    'email,first_name\n'
                    f'valid-{suffix}@example.com,Valid\n'
                    f'bad-{suffix}@example.com,Bad\x00Name\n'
                    f'later-{suffix}@example.com,Later\n'
                )

                result = import_leads_from_csv(
                    csv_data,
                    str(self.organization.id),
                    str(job.id),
                    column_mapping=mapping,
                )

                job.refresh_from_db()
                # The NUL row is rejected, but rows after it still import.
                self.assertIn('2 new, 0 updated, 1 failed', result)
                self.assertEqual(job.total_rows, 3)
                self.assertEqual(job.imported_count, 2)
                self.assertEqual(job.failed_count, 1)
                self.assertEqual(len(job.error_log), 1)
                self.assertEqual(job.error_log[0]['row'], 3)
                self.assertIn('Malformed CSV', job.error_log[0]['error'])
                self.assertTrue(
                    Lead.objects.filter(
                        organization=self.organization,
                        email=f'valid-{suffix}@example.com',
                    ).exists()
                )
                self.assertTrue(
                    Lead.objects.filter(
                        organization=self.organization,
                        email=f'later-{suffix}@example.com',
                    ).exists()
                )

    def test_import_records_oversized_csv_field_without_losing_job_counts(self):
        original_limit = csv.field_size_limit()
        csv.field_size_limit(32)
        try:
            for mapping in (None, ['email', 'company']):
                with self.subTest(mapping=mapping):
                    suffix = 'mapped' if mapping else 'auto'
                    job = self._make_job(f'oversized-field-{suffix}.csv')
                    csv_data = (
                        'email,company\n'
                        f'valid-{suffix}@example.com,Acme\n'
                        f"bad-{suffix}@example.com,{'x' * 64}\n"
                        f'later-{suffix}@example.com,Later\n'
                    )

                    result = import_leads_from_csv(
                        csv_data,
                        str(self.organization.id),
                        str(job.id),
                        column_mapping=mapping,
                    )

                    job.refresh_from_db()
                    self.assertIn('1 new, 0 updated, 1 failed', result)
                    self.assertEqual(job.total_rows, 2)
                    self.assertEqual(job.imported_count, 1)
                    self.assertEqual(job.failed_count, 1)
                    self.assertEqual(len(job.error_log), 1)
                    self.assertEqual(job.error_log[0]['row'], 3)
                    self.assertIn('Malformed CSV', job.error_log[0]['error'])
                    self.assertTrue(
                        Lead.objects.filter(
                            organization=self.organization,
                            email=f'valid-{suffix}@example.com',
                        ).exists()
                    )
                    self.assertFalse(
                        Lead.objects.filter(
                            organization=self.organization,
                            email=f'later-{suffix}@example.com',
                        ).exists()
                    )
        finally:
            csv.field_size_limit(original_limit)

    def test_import_preserves_terminal_csv_error_when_error_log_is_full(self):
        original_limit = csv.field_size_limit()
        csv.field_size_limit(32)
        try:
            job = self._make_job('full-error-log.csv')
            invalid_rows = '\n'.join(',Acme' for _ in range(100))
            csv_data = (
                'email,company\n'
                f'{invalid_rows}\n'
                f"bad@example.com,{'x' * 64}\n"
            )

            import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

            job.refresh_from_db()
            self.assertEqual(job.failed_count, 101)
            self.assertLessEqual(len(job.error_log), 100)
            self.assertIn('Malformed CSV', job.error_log[-1]['error'])
        finally:
            csv.field_size_limit(original_limit)

    def test_import_nul_row_does_not_evict_errors_from_full_error_log(self):
        job = self._make_job('full-error-log-nul.csv')
        invalid_rows = '\n'.join(',Acme' for _ in range(100))
        csv_data = (
            'email,company\n'
            f'{invalid_rows}\n'
            'bad@example.com,Bad\x00Name\n'
            'later@example.com,Later\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        job.refresh_from_db()
        self.assertEqual(job.failed_count, 101)
        self.assertEqual(job.imported_count, 1)
        self.assertEqual(len(job.error_log), 100)
        self.assertTrue(
            all('Missing email' in entry['error'] for entry in job.error_log)
        )

    def test_import_enforces_field_max_length_bounds_and_linkedin_url_scheme(self):
        job = self._make_job('bounds-and-urls.csv')
        long_first = 'A' * 101
        long_company = 'C' * 256
        long_phone = '1' * 55
        long_linkedin = 'https://www.linkedin.com/in/' + ('x' * 240)
        csv_data = (
            'email,first_name,last_name,company,linkedin_url,phone\n'
            f'longfirst@example.com,{long_first},Doe,Acme,https://linkedin.com/in/ok,+12345\n'
            f'longcomp@example.com,Jane,Doe,{long_company},https://linkedin.com/in/ok,+12345\n'
            f'longphone@example.com,Jane,Doe,Acme,https://linkedin.com/in/ok,{long_phone}\n'
            f'longli@example.com,Jane,Doe,Acme,{long_linkedin},+12345\n'
            'badurl1@example.com,Jane,Doe,Acme,javascript:alert(1),+12345\n'
            'badurl2@example.com,Jane,Doe,Acme,ftp://linkedin.com/in/jane,+12345\n'
            'ok@example.com,Jane,Doe,Acme,https://linkedin.com/in/jane,+1234567890\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        job.refresh_from_db()
        self.assertEqual(job.total_rows, 7)
        self.assertEqual(job.imported_count, 1)
        self.assertEqual(job.failed_count, 6)
        self.assertEqual(len(job.error_log), 6)
        self.assertTrue(all('data' not in entry for entry in job.error_log))
        self.assertIn('linkedin_url', job.error_log[3]['error'])
        self.assertTrue(Lead.objects.filter(organization=self.organization, email='ok@example.com').exists())

    def test_import_sanitizes_unexpected_save_errors_without_exposing_raw_db_error(self):
        job = self._make_job('db-error.csv')
        csv_data = 'email,first_name\nsafe@example.com,Alice\n'

        with patch('leads.tasks.Lead.objects.all_tenants') as mock_mgr:
            mock_mgr.return_value.filter.return_value.first.return_value = None
            mock_mgr.return_value.create.side_effect = RuntimeError('DETAIL: raw postgres constraint secret')
            import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        job.refresh_from_db()
        self.assertEqual(job.failed_count, 1)
        self.assertEqual(job.error_log[0]['error'], 'Failed to save lead record')
        self.assertNotIn('raw postgres', json.dumps(job.error_log))

    def test_validate_linkedin_url_edge_cases(self):
        from leads.tasks import _validate_linkedin_url

        valid_urls = [
            '',
            'https://linkedin.com/in/jane',
            'http://linkedin.com/in/jane',
            'https://www.linkedin.com/in/jane-doe/',
            'https://uk.linkedin.com/in/jane-doe?trk=123',
            'https://www.linkedin.com:443/company/acme',
            'HTTPS://WWW.LINKEDIN.COM/in/jane',
            'https://lnkd.in/dQw4w9Wg',
            'https://profiles.example.com/in/jane-doe',
            'https://example.org:8443/team/jane',
            'https://[2001:db8::1]/in/jane',
            'https://192.0.2.10/in/jane',
        ]
        for url in valid_urls:
            with self.subTest(valid=url):
                self.assertTrue(_validate_linkedin_url(url))

        invalid_urls = [
            'https://[invalid-ipv6',
            'https://2001:db8::1/in/jane',
            'https://[::1]:/in/jane',
            'https:///in/jane',
            'https://:8080/in/jane',
            'http://',
            'https://linkedin.com:/in/jane',
            'https://linkedin.com:0/in/jane',
            'https://linkedin.com:-1/in/jane',
            'https://linkedin.com:abc/in/jane',
            'https://linkedin.com:99999/in/jane',
            'https://linkedin.com:80:80/in/jane',
            'https://user:pass@linkedin.com/in/jane',
            'https://linkedin.com@evil.com/in/jane',
            'https://@linkedin.com/in/jane',
            'https://singlelabel/in/jane',
            'https://linkedin.com./in/jane',
            'https://.linkedin.com/in/jane',
            'https://www..linkedin.com/in/jane',
            'https://-bad.example.com/in/jane',
            'https://linkedin.com/in/jane doe',
            'https://linkedin.com/in/jane\ndoe',
            'https://linkedin.com/in/jane\tdoe',
            'https://linkedin.com\\@evil.com/in/jane',
            'javascript:alert(1)',
            'ftp://linkedin.com/in/jane',
            '//linkedin.com/in/jane',
            'linkedin.com/in/jane',
            f"https://{'a' * 64}.example.com/in/jane",
            f"https://{'.'.join(['a' * 60] * 4)}.example.com/in/jane",
            f"https://www.linkedin.com/in/{'a' * 2030}",
        ]
        for url in invalid_urls:
            with self.subTest(invalid=url):
                self.assertFalse(_validate_linkedin_url(url))

    def test_import_handles_malformed_linkedin_urls_and_continues_valid_rows(self):
        job = self._make_job('malformed-urls.csv')
        csv_data = (
            'email,first_name,last_name,company,linkedin_url,phone\n'
            'badipv6@example.com,Jane,Doe,Acme,https://[invalid-ipv6,+12345\n'
            'unbracketedv6@example.com,Jane,Doe,Acme,https://2001:db8::1/in/jane,+12345\n'
            'nohost@example.com,Jane,Doe,Acme,https:///in/jane,+12345\n'
            'onlyport@example.com,Jane,Doe,Acme,https://:8080/in/jane,+12345\n'
            'emptyport@example.com,Jane,Doe,Acme,https://linkedin.com:/in/jane,+12345\n'
            'zeroport@example.com,Jane,Doe,Acme,https://linkedin.com:0/in/jane,+12345\n'
            'badport1@example.com,Jane,Doe,Acme,https://linkedin.com:abc/in/jane,+12345\n'
            'badport2@example.com,Jane,Doe,Acme,https://linkedin.com:99999/in/jane,+12345\n'
            'userinfo@example.com,Jane,Doe,Acme,https://user:pass@linkedin.com/in/jane,+12345\n'
            'singlelabel@example.com,Jane,Doe,Acme,https://not-a-domain/in/jane,+12345\n'
            'badscheme@example.com,Jane,Doe,Acme,javascript:alert(1),+12345\n'
            'spaceurl@example.com,Jane,Doe,Acme,https://linkedin.com/in/jane doe,+12345\n'
            'valid1@example.com,Valid,One,Acme,https://www.linkedin.com/in/valid-user,+1234567890\n'
            'valid2@example.com,Valid,Two,Acme,https://lnkd.in/dQw4w9Wg,+1234567890\n'
            'valid3@example.com,Valid,Three,Acme,https://profiles.example.com/team/three,+1234567890\n'
            'valid4@example.com,Valid,Four,Acme,,+1234567890\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        job.refresh_from_db()
        self.assertEqual(job.total_rows, 16)
        self.assertEqual(job.imported_count, 4)
        self.assertEqual(job.failed_count, 12)
        self.assertEqual(len(job.error_log), 12)
        self.assertTrue(all(entry['error'] == 'Invalid LinkedIn URL' for entry in job.error_log))
        self.assertEqual(
            set(Lead.objects.filter(organization=self.organization).values_list('email', flat=True)),
            {'valid1@example.com', 'valid2@example.com', 'valid3@example.com', 'valid4@example.com'},
        )

    def test_import_caps_error_log_at_100_and_bounds_stored_error_details(self):
        job = self._make_job('error-cap.csv')
        oversized_email = ('a' * 400) + '@example.com'
        rows = [f'{oversized_email},Jane,Doe']
        rows.extend(f'bad{i}@,Jane,Doe' for i in range(119))
        csv_data = 'email,first_name,last_name\n' + '\n'.join(rows) + '\n'

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        job.refresh_from_db()
        self.assertEqual(job.total_rows, 120)
        self.assertEqual(job.imported_count, 0)
        self.assertEqual(job.failed_count, 120)
        self.assertEqual(len(job.error_log), 100)
        self.assertLessEqual(len(job.error_log[0]['email']), 254)
        self.assertTrue(job.error_log[0]['email'].endswith('...'))
        self.assertTrue(all('data' not in entry for entry in job.error_log))

    def test_import_error_log_sanitizes_control_chars_and_bounds_total_payload_bytes(self):
        from leads.tasks import _append_import_error

        error_log = []
        _append_import_error(error_log, 2, 'bad\x00user\n@example.com', 'Err\x00\r\n' + ('x' * 400))
        self.assertEqual(len(error_log), 1)
        self.assertNotIn('\x00', error_log[0]['email'])
        self.assertNotIn('\n', error_log[0]['email'])
        self.assertNotIn('\x00', error_log[0]['error'])
        self.assertLessEqual(len(error_log[0]['error']), 255)
        self.assertTrue(error_log[0]['error'].endswith('...'))

        job = self._make_job('byte-cap.csv')
        rows = '\n'.join(f'invalid-email-{i}@,Jane,Doe' for i in range(25))
        csv_data = f'email,first_name,last_name\n{rows}\n'
        with patch('leads.tasks.MAX_IMPORT_ERROR_LOG_BYTES', 512):
            import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        job.refresh_from_db()
        self.assertEqual(job.total_rows, 25)
        self.assertEqual(job.failed_count, 25)
        self.assertLess(len(job.error_log), 25)
        self.assertLessEqual(
            len(json.dumps(job.error_log, separators=(',', ':')).encode('utf-8')),
            512,
        )

    def test_mapped_import_handles_empty_csv_without_crashing(self):
        job = self._make_job('empty-mapped.csv')
        import_leads_from_csv('', str(self.organization.id), str(job.id), column_mapping=['email'])
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 0)
        self.assertEqual(job.imported_count, 0)
        self.assertEqual(job.failed_count, 0)

    def test_blocked_idna2008_domain_distinguishes_sharp_s_from_ss(self):
        self._block_domain('xn--strae-oqa.de')
        job = self._make_job('blocked-idna2008.csv')
        csv_data = (
            'email,first_name\n'
            'user@straße.de,Blocked\n'
            'user@strasse.de,Allowed\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        self.assertEqual(
            list(
                Lead.objects.filter(organization=self.organization)
                .values_list('email', 'first_name')
            ),
            [('user@strasse.de', 'Allowed')],
        )
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 2)
        self.assertEqual(job.imported_count, 1)
        self.assertEqual(job.failed_count, 1)
        self.assertEqual(len(job.error_log), 1)
        self.assertEqual(job.error_log[0]['email'], 'user@straße.de')
        self.assertEqual(job.error_log[0]['error'], 'Blocked domain')

    def test_address_literals_remain_importable_with_blocked_domains(self):
        self._block_domain('example.com')
        job = self._make_job('address-literals.csv')
        csv_data = (
            'email,first_name\n'
            'literal4@[127.0.0.1],IPv4\n'
            'literal6@[2001:db8::1],IPv6\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        self.assertEqual(
            list(
                Lead.objects.filter(organization=self.organization)
                .order_by('email')
                .values_list('email', 'first_name')
            ),
            [
                ('literal4@[127.0.0.1]', 'IPv4'),
                ('literal6@[2001:db8::1]', 'IPv6'),
            ],
        )
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 2)
        self.assertEqual(job.imported_count, 2)
        self.assertEqual(job.failed_count, 0)
        self.assertEqual(job.error_log, [])

    def test_invalid_idna_domain_is_rejected_without_aborting_import(self):
        self._block_domain('example.com')
        job = self._make_job('invalid-idna.csv')
        invalid_email = f"user@{'a' * 60}ü.de"
        csv_data = (
            'email,first_name\n'
            f'{invalid_email},Invalid\n'
            'allowed@safe.test,Allowed\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        allowed = Lead.objects.filter(organization=self.organization)
        self.assertEqual(
            list(allowed.values_list('email', 'first_name')),
            [('allowed@safe.test', 'Allowed')],
        )
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 2)
        self.assertEqual(job.imported_count, 1)
        self.assertEqual(job.failed_count, 1)
        self.assertEqual(len(job.error_log), 1)
        self.assertEqual(job.error_log[0]['email'], invalid_email)
        self.assertEqual(job.error_log[0]['error'], 'Invalid email format')

    def test_blocked_domain_does_not_match_partial_domain_suffix(self):
        self._block_domain('example.com')
        job = self._make_job('blocked-boundary.csv')
        csv_data = (
            'email,first_name\n'
            'blocked@example.com,Blocked\n'
            'allowed@notexample.com,Allowed\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        self.assertFalse(
            Lead.objects.filter(organization=self.organization, email='blocked@example.com').exists()
        )
        self.assertTrue(
            Lead.objects.filter(organization=self.organization, email='allowed@notexample.com').exists()
        )
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 2)
        self.assertEqual(job.imported_count, 1)
        self.assertEqual(job.failed_count, 1)
        self.assertEqual(job.error_log[0]['error'], 'Blocked domain')

    def test_blocked_domain_is_isolated_per_organization(self):
        other_organization = Organization.objects.create(name='Other Import Org')
        self._block_domain('isolated.example.com')
        allowed_job = self._make_job('isolated-other.csv', other_organization)
        blocked_job = self._make_job('isolated-current.csv')
        csv_data = (
            'email,first_name\n'
            'user@isolated.example.com,User\n'
        )

        import_leads_from_csv(csv_data, str(other_organization.id), str(allowed_job.id))
        import_leads_from_csv(csv_data, str(self.organization.id), str(blocked_job.id))

        self.assertTrue(
            Lead.objects.filter(organization=other_organization, email='user@isolated.example.com').exists()
        )
        self.assertFalse(
            Lead.objects.filter(organization=self.organization, email='user@isolated.example.com').exists()
        )
        allowed_job.refresh_from_db()
        self.assertEqual(allowed_job.imported_count, 1)
        self.assertEqual(allowed_job.failed_count, 0)
        blocked_job.refresh_from_db()
        self.assertEqual(blocked_job.imported_count, 0)
        self.assertEqual(blocked_job.failed_count, 1)
        self.assertEqual(blocked_job.error_log[0]['error'], 'Blocked domain')

    def test_existing_lead_on_blocked_domain_is_not_modified(self):
        lead = _make_lead(
            self.organization,
            'existing@blocked.example.com',
            first_name='Original',
            last_name='Person',
            company='Old Co',
            phone='+15550001111',
            linkedin_url='https://linkedin.com/in/original',
            custom_variables={'industry': 'Old'},
        )
        self._block_domain()
        job = self._make_job('blocked-existing.csv')
        csv_data = (
            'email,first_name,last_name,company,phone,linkedin_url,Industry\n'
            'existing@blocked.example.com,Changed,New,New Co,+15559998888,https://linkedin.com/in/new,New\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        lead.refresh_from_db()
        self.assertEqual(lead.first_name, 'Original')
        self.assertEqual(lead.last_name, 'Person')
        self.assertEqual(lead.company, 'Old Co')
        self.assertEqual(lead.phone, '+15550001111')
        self.assertEqual(lead.linkedin_url, 'https://linkedin.com/in/original')
        self.assertEqual(lead.custom_variables, {'industry': 'Old'})
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 1)
        self.assertEqual(job.imported_count, 0)
        self.assertEqual(job.failed_count, 1)
        self.assertEqual(job.error_log[0]['error'], 'Blocked domain')

    def test_mixed_import_processes_allowed_rows_and_records_blocked_rows(self):
        self._block_domain()
        job = self._make_job('mixed-import.csv')
        csv_data = (
            'email,first_name,Industry\n'
            'allowed1@example.com,Allowed One,SaaS\n'
            'blocked1@blocked.example.com,Blocked One,Spam\n'
            'blocked2@sub.blocked.example.com,Blocked Two,Spam\n'
            'allowed2@other.example.com,Allowed Two,Fintech\n'
        )

        import_leads_from_csv(csv_data, str(self.organization.id), str(job.id))

        allowed = Lead.objects.filter(organization=self.organization).order_by('email')
        self.assertEqual(
            list(allowed.values_list('email', 'first_name', 'custom_variables')),
            [
                ('allowed1@example.com', 'Allowed One', {'industry': 'SaaS'}),
                ('allowed2@other.example.com', 'Allowed Two', {'industry': 'Fintech'}),
            ],
        )
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 4)
        self.assertEqual(job.imported_count, 2)
        self.assertEqual(job.failed_count, 2)
        self.assertEqual([entry['row'] for entry in job.error_log], [3, 4])
        self.assertEqual(
            [entry['email'] for entry in job.error_log],
            ['blocked1@blocked.example.com', 'blocked2@sub.blocked.example.com'],
        )
        self.assertEqual([entry['error'] for entry in job.error_log], ['Blocked domain', 'Blocked domain'])

    def test_mapped_import_preserves_fields_merges_custom_variables_and_blocks_domains(self):
        lead = _make_lead(
            self.organization,
            'mapped@example.com',
            first_name='Old',
            last_name='Smith',
            company='Old Co',
            phone='+15551234567',
            linkedin_url='https://linkedin.com/in/mapped',
            custom_variables={'industry': 'Old', 'keep': 'yes'},
        )
        self._block_domain()
        job = self._make_job('mapped-import.csv')
        csv_data = (
            'Work Email,Given Name,Industry,Region\n'
            'MAPPED@Example.com,Updated,Fintech,EMEA\n'
            'blocked@blocked.example.com,Blocked,Spam,Nowhere\n'
        )

        import_leads_from_csv(
            csv_data,
            str(self.organization.id),
            str(job.id),
            column_mapping=['email', 'first_name', None, None],
        )

        lead.refresh_from_db()
        self.assertEqual(lead.first_name, 'Updated')
        self.assertEqual(lead.last_name, 'Smith')
        self.assertEqual(lead.company, 'Old Co')
        self.assertEqual(lead.phone, '+15551234567')
        self.assertEqual(lead.linkedin_url, 'https://linkedin.com/in/mapped')
        self.assertEqual(
            lead.custom_variables,
            {'industry': 'Fintech', 'keep': 'yes', 'region': 'EMEA'},
        )
        self.assertFalse(
            Lead.objects.filter(organization=self.organization, email='blocked@blocked.example.com').exists()
        )
        self.assertEqual(Lead.objects.filter(organization=self.organization).count(), 1)
        job.refresh_from_db()
        self.assertEqual(job.total_rows, 2)
        self.assertEqual(job.imported_count, 1)
        self.assertEqual(job.failed_count, 1)
        self.assertEqual(job.error_log[0]['error'], 'Blocked domain')


class LeadCsvMappingTests(APITestCase):
    preview_url = '/api/v1/leads/preview_csv/'
    import_url = '/api/v1/leads/import_csv/'

    def setUp(self):
        self.organization = Organization.objects.create(name='Mapping Org')
        self.user = _make_user(self.organization)
        self.client.force_authenticate(self.user)

    @staticmethod
    def upload(contents):
        return SimpleUploadedFile('contacts.csv', contents, content_type='text/csv')

    def test_suggestions_are_conservative_and_one_to_one(self):
        headers = ['E-mail', 'Frist Name', 'Surname', 'Telephone', 'Industry', '']
        self.assertEqual(suggest_fields(headers), ['email', 'first_name', 'last_name', 'phone', None, None])
        self.assertEqual(suggest_fields(['Mail Address', 'Email Address']), [None, None])
        self.assertEqual(suggest_fields(['Work Emaill', 'Email']), [None, 'email'])

    def test_preview_then_import_uses_user_override_and_preserves_custom_fields(self):
        contents = (
            '\ufeff"Mail Address";Name;Name;Industry\n'
            'mapped@example.com;Lee;Chen;Education\n'
        ).encode('utf-8')
        preview = self.client.post(self.preview_url, {'file': self.upload(contents)}, format='multipart')
        self.assertEqual(preview.status_code, status.HTTP_200_OK)
        self.assertEqual(preview.data['headers'], ['Mail Address', 'Name', 'Name', 'Industry'])
        self.assertEqual(preview.data['suggestions'], ['email', None, None, None])
        self.assertFalse(Lead.objects.exists())
        self.assertFalse(LeadImportJob.objects.exists())

        mapping = {'headers': preview.data['headers'], 'fields': ['email', 'first_name', 'last_name', None]}
        result = self.client.post(
            self.import_url, {'file': self.upload(contents), 'mapping': json.dumps(mapping)}, format='multipart',
        )
        self.assertEqual(result.status_code, status.HTTP_202_ACCEPTED)
        lead = Lead.objects.get(organization=self.organization, email='mapped@example.com')
        self.assertEqual((lead.first_name, lead.last_name), ('Lee', 'Chen'))
        self.assertEqual(lead.custom_variables, {'industry': 'Education'})
        self.assertEqual(LeadImportJob.objects.get(id=result.data['job_id']).imported_count, 1)

    def test_invalid_mapping_does_not_enqueue_an_import(self):
        headers = ['Primary', 'Secondary']
        cases = [
            {'headers': headers[::-1], 'fields': ['email', None]},
            {'headers': headers, 'fields': ['email', 'email']},
            {'headers': headers, 'fields': ['email', 'organization']},
            {'headers': headers, 'fields': ['first_name', None]},
            {'headers': headers, 'fields': ['email']},
        ]
        with patch('leads.tasks.import_leads_from_csv.delay') as enqueue:
            for mapping in cases:
                with self.subTest(mapping=mapping):
                    result = self.client.post(self.import_url, {
                        'file': self.upload(b'Primary,Secondary\nfirst@example.com,Sam\n'),
                        'mapping': json.dumps(mapping),
                    }, format='multipart')
                    self.assertEqual(result.status_code, status.HTTP_400_BAD_REQUEST)
            enqueue.assert_not_called()
        self.assertFalse(LeadImportJob.objects.exists())

    def test_non_dict_mapping_is_rejected_without_enqueueing(self):
        with patch('leads.tasks.import_leads_from_csv.delay') as enqueue:
            for mapping in ([], 'ping', 42, None):
                with self.subTest(mapping=mapping):
                    result = self.client.post(self.import_url, {
                        'file': self.upload(b'Email,Name\nfirst@example.com,Sam\n'),
                        'mapping': json.dumps(mapping),
                    }, format='multipart')
                    self.assertEqual(result.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertIn('mapping', result.data['error'].lower())
            enqueue.assert_not_called()
        self.assertFalse(LeadImportJob.objects.exists())

    def test_csv_task_arguments_are_json_serializable(self):
        with patch('leads.tasks.import_leads_from_csv.delay') as enqueue:
            self.client.post(self.import_url, {
                'file': self.upload(b'email\nfirst@example.com\n'),
            }, format='multipart')
        enqueue.assert_called_once()
        args, kwargs = enqueue.call_args
        self.assertEqual(args[1], str(self.user.organization_id))
        json.dumps([args, kwargs])

    def test_header_only_and_empty_csv_are_rejected_without_enqueueing(self):
        cases = [
            b'Email,Name\n',
            b'Email,Name',
            b'Email,Name\n\n, \n',
            b'',
            b'\n\n',
        ]
        with patch('leads.tasks.import_leads_from_csv.delay') as enqueue:
            for contents in cases:
                with self.subTest(contents=contents):
                    result = self.client.post(
                        self.import_url, {'file': self.upload(contents)}, format='multipart',
                    )
                    self.assertEqual(result.status_code, status.HTTP_400_BAD_REQUEST)
            enqueue.assert_not_called()
        self.assertFalse(LeadImportJob.objects.exists())

    def test_header_only_csv_with_mapping_is_rejected(self):
        mapping = {'headers': ['Email', 'Name'], 'fields': ['email', 'first_name']}
        with patch('leads.tasks.import_leads_from_csv.delay') as enqueue:
            result = self.client.post(self.import_url, {
                'file': self.upload(b'Email,Name\n'),
                'mapping': json.dumps(mapping),
            }, format='multipart')
            self.assertEqual(result.status_code, status.HTTP_400_BAD_REQUEST)
            enqueue.assert_not_called()
        self.assertFalse(LeadImportJob.objects.exists())

    def test_preview_requires_same_role_as_import(self):
        self.user.role = User.ROLE_MEMBER
        self.user.save(update_fields=['role'])
        for url in (self.preview_url, self.import_url):
            with self.subTest(url=url):
                result = self.client.post(url, {'file': self.upload(b'Email\n')}, format='multipart')
                self.assertEqual(result.status_code, status.HTTP_403_FORBIDDEN)

    def test_preview_reuses_upload_limit(self):
        with patch('leads.views.MAX_CSV_IMPORT_BYTES', 5):
            result = self.client.post(self.preview_url, {'file': self.upload(b'Email,Company\n')}, format='multipart')
        self.assertEqual(result.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(LeadImportJob.objects.exists())


class BlockedDomainPermissionTests(APITestCase):
    list_url = '/api/v1/blocked-domains/'

    def setUp(self):
        self.organization = Organization.objects.create(name='Blocked Domain Org')
        self.admin = _make_user(self.organization, email='admin@example.com')
        self.manager = User.objects.create_user(
            email='manager@example.com', password='testpass123',
            organization=self.organization, role=User.ROLE_MANAGER,
        )
        self.member = User.objects.create_user(
            email='member@example.com', password='testpass123',
            organization=self.organization, role=User.ROLE_MEMBER,
        )
        self.blocked = BlockedDomain.objects.create(
            organization=self.organization, domain='spam.example.com',
        )
        self.detail_url = f'{self.list_url}{self.blocked.id}/'

    def test_member_can_list_and_retrieve_blocked_domains(self):
        self.client.force_authenticate(self.member)
        self.assertEqual(self.client.get(self.list_url).status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get(self.detail_url).status_code, status.HTTP_200_OK)

    def test_member_cannot_write_blocked_domains(self):
        self.client.force_authenticate(self.member)
        created = self.client.post(
            self.list_url, {'domain': 'evil.example.com'}, format='json',
        )
        self.assertEqual(created.status_code, status.HTTP_403_FORBIDDEN)
        patched = self.client.patch(
            self.detail_url, {'domain': 'changed.example.com'}, format='json',
        )
        self.assertEqual(patched.status_code, status.HTTP_403_FORBIDDEN)
        deleted = self.client.delete(self.detail_url)
        self.assertEqual(deleted.status_code, status.HTTP_403_FORBIDDEN)
        self.blocked.refresh_from_db()
        self.assertEqual(self.blocked.domain, 'spam.example.com')
        self.assertFalse(
            BlockedDomain.objects.filter(domain='evil.example.com').exists()
        )

    def test_manager_and_admin_can_write_blocked_domains(self):
        for user, domain in ((self.manager, 'manager.example.com'),
                             (self.admin, 'admin.example.com')):
            with self.subTest(role=user.role):
                self.client.force_authenticate(user)
                created = self.client.post(
                    self.list_url, {'domain': domain}, format='json',
                )
                self.assertEqual(created.status_code, status.HTTP_201_CREATED)
                detail = f"{self.list_url}{created.data['id']}/"
                patched = self.client.patch(
                    detail, {'domain': 'renamed-' + domain}, format='json',
                )
                self.assertEqual(patched.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    self.client.delete(detail).status_code,
                    status.HTTP_204_NO_CONTENT,
                )


    def test_duplicate_blocked_domain_returns_field_error(self):
        self.client.force_authenticate(self.admin)
        for domain in ('spam.example.com', ' SPAM.Example.COM ', 'https://spam.example.com/path'):
            with self.subTest(domain=domain):
                response = self.client.post(self.list_url, {'domain': domain}, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('domain', response.data)
                self.assertEqual(BlockedDomain.objects.filter(organization=self.organization).count(), 1)

    def test_legacy_mixed_case_duplicate_returns_400(self):
        BlockedDomain.objects.filter(pk=self.blocked.pk).update(domain='SPAM.Example.COM')
        self.client.force_authenticate(self.admin)
        response = self.client.post(self.list_url, {'domain': 'spam.example.com'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('domain', response.data)

    def test_other_organization_can_block_same_domain(self):
        other = Organization.objects.create(name='Other Blocked Domain Org')
        admin = _make_user(other, email='other-block-admin@example.com')
        self.client.force_authenticate(admin)
        response = self.client.post(self.list_url, {'domain': ' SPAM.Example.COM '}, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(BlockedDomain.objects.filter(organization=other, domain='spam.example.com').exists())

    def test_update_excludes_current_domain_but_rejects_other_duplicate(self):
        self.client.force_authenticate(self.admin)
        response = self.client.patch(self.detail_url, {'domain': 'SPAM.Example.COM'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        BlockedDomain.objects.create(organization=self.organization, domain='other.example.com')
        response = self.client.patch(self.detail_url, {'domain': 'OTHER.EXAMPLE.COM'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('domain', response.data)
        self.blocked.refresh_from_db()
        self.assertEqual(self.blocked.domain, 'spam.example.com')


class LeadIsolationAPITests(APITestCase):
    def setUp(self):
        self.org_a = Organization.objects.create(name='Org A')
        self.org_b = Organization.objects.create(name='Org B')
        self.user_a = User.objects.create_user(
            email='orga@example.com',
            password='StrongPass123!',
            organization=self.org_a,
            role=User.ROLE_ADMIN,
        )
        self.user_b = User.objects.create_user(
            email='orgb@example.com',
            password='StrongPass123!',
            organization=self.org_b,
            role=User.ROLE_ADMIN,
        )
        self.member_a = User.objects.create_user(
            email='member-a@example.com',
            password='StrongPass123!',
            organization=self.org_a,
            role=User.ROLE_MEMBER,
        )
        self.manager_a = User.objects.create_user(
            email='manager-a@example.com',
            password='StrongPass123!',
            organization=self.org_a,
            role=User.ROLE_MANAGER,
        )

        self.lead_a = Lead.objects.create(
            organization=self.org_a,
            email='a-lead@example.com',
            first_name='Lead',
            last_name='A',
        )
        self.lead_b = Lead.objects.create(
            organization=self.org_b,
            email='b-lead@example.com',
            first_name='Lead',
            last_name='B',
        )

    def test_list_leads_returns_only_current_users_organization(self):
        self.client.force_authenticate(self.user_a)
        response = self.client.get('/api/v1/leads/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        emails = {item['email'] for item in response.data}
        self.assertIn(self.lead_a.email, emails)
        self.assertNotIn(self.lead_b.email, emails)

    def test_create_lead_attaches_to_current_users_organization(self):
        self.client.force_authenticate(self.user_b)
        response = self.client.post(
            '/api/v1/leads/',
            {
                'email': 'new-orgb-lead@example.com',
                'first_name': 'New',
                'last_name': 'Lead',
                'company': 'OrgB Co',
            },
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        created = Lead.objects.get(email='new-orgb-lead@example.com')
        self.assertEqual(created.organization_id, self.org_b.id)

    def test_delete_all_removes_only_current_users_organization_leads(self):
        self.client.force_authenticate(self.user_a)
        response = self.client.delete('/api/v1/leads/delete-all/')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(Lead.objects.filter(id=self.lead_a.id).exists())
        self.assertTrue(Lead.objects.filter(id=self.lead_b.id).exists())

    def test_delete_all_ignores_list_filters_and_reports_lead_count(self):
        tagged = Lead.objects.filter(organization=self.org_a).first()
        self.assertIsNotNone(tagged)
        tag = _make_tag(self.org_a, 'Cascade')
        LeadTag.objects.create(lead=tagged, tag=tag, organization=self.org_a)
        org_lead_count = Lead.objects.filter(organization=self.org_a).count()

        self.client.force_authenticate(self.user_a)
        response = self.client.delete('/api/v1/leads/delete-all/?status=active&search=nobody')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data['message'],
            f'Successfully deleted {org_lead_count} leads.',
        )
        self.assertFalse(Lead.objects.filter(organization=self.org_a).exists())
        self.assertTrue(Lead.objects.filter(id=self.lead_b.id).exists())

    def test_member_can_list_but_cannot_create_leads(self):
        self.client.force_authenticate(self.member_a)

        list_response = self.client.get('/api/v1/leads/')
        create_response = self.client.post(
            '/api/v1/leads/',
            {'email': 'blocked-member-create@example.com'},
            format='json',
        )

        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        self.assertEqual(create_response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Lead.objects.filter(email='blocked-member-create@example.com').exists())

    def test_member_cannot_delete_all_leads(self):
        self.client.force_authenticate(self.member_a)

        response = self.client.delete('/api/v1/leads/delete-all/')

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Lead.objects.filter(id=self.lead_a.id).exists())

    def test_manager_can_create_and_delete_organization_leads(self):
        self.client.force_authenticate(self.manager_a)

        create_response = self.client.post(
            '/api/v1/leads/',
            {'email': 'manager-created@example.com'},
            format='json',
        )
        delete_response = self.client.delete('/api/v1/leads/delete-all/')

        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(delete_response.status_code, status.HTTP_200_OK)
        self.assertFalse(Lead.objects.filter(organization=self.org_a).exists())
        self.assertTrue(Lead.objects.filter(id=self.lead_b.id).exists())

    def test_blocked_domain_create_normalizes_domain_for_current_organization(self):
        self.client.force_authenticate(self.user_a)

        response = self.client.post(
            '/api/v1/blocked-domains/',
            {'domain': 'HTTPS://Competitor.COM/path'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        blocked_domain = BlockedDomain.objects.get(organization=self.org_a)
        self.assertEqual(blocked_domain.domain, 'competitor.com')

    def test_blocked_domain_list_is_scoped_to_current_organization(self):
        BlockedDomain.objects.create(organization=self.org_a, domain='orga.test')
        BlockedDomain.objects.create(organization=self.org_b, domain='orgb.test')
        self.client.force_authenticate(self.user_a)

        response = self.client.get('/api/v1/blocked-domains/')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        domains = {item['domain'] for item in response.data}
        self.assertEqual(domains, {'orga.test'})

    def test_import_history_endpoint_is_scoped_and_paginated(self):
        LeadImportJob.objects.create(
            organization=self.org_a,
            filename='orga.csv',
            total_rows=2,
            imported_count=1,
            failed_count=1,
            error_log=[{'row': 3, 'email': 'bad@example.com', 'error': 'Invalid email format'}],
        )
        LeadImportJob.objects.create(
            organization=self.org_b,
            filename='orgb.csv',
            total_rows=1,
            imported_count=1,
            failed_count=0,
            error_log=[],
        )

        self.client.force_authenticate(self.user_a)
        response = self.client.get('/api/v1/lead-import-jobs/')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('results', response.data)
        self.assertEqual(response.data['count'], 1)
        self.assertEqual(response.data['results'][0]['filename'], 'orga.csv')


# ── New tests for Issue #244 ───────────────────────────────────────────────────

class TagColorTests(APITestCase):
    """Tags should persist a custom hex color and expose it via the API."""

    def setUp(self):
        self.org = Organization.objects.create(name='Color Org')
        self.user = _make_user(self.org)

    def test_create_tag_with_default_color(self):
        self.client.force_authenticate(self.user)
        resp = self.client.post('/api/v1/tags/', {'name': 'VIP'}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resp.data['color'], '#6366f1')

    def test_create_tag_with_custom_color(self):
        self.client.force_authenticate(self.user)
        resp = self.client.post(
            '/api/v1/tags/', {'name': 'Hot Lead', 'color': '#ef4444'}, format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resp.data['color'], '#ef4444')

    def test_update_tag_color(self):
        tag = _make_tag(self.org, 'Old Color', color='#000000')
        self.client.force_authenticate(self.user)
        resp = self.client.patch(
            f'/api/v1/tags/{tag.id}/', {'color': '#22c55e'}, format='json'
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        tag.refresh_from_db()
        self.assertEqual(tag.color, '#22c55e')

    def test_tag_list_includes_color(self):
        _make_tag(self.org, 'Enterprise', color='#f59e0b')
        self.client.force_authenticate(self.user)
        resp = self.client.get('/api/v1/tags/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        colors = {t['color'] for t in resp.data}
        self.assertIn('#f59e0b', colors)

    def test_tag_scoped_to_organization(self):
        other_org = Organization.objects.create(name='Other Org')
        _make_tag(other_org, 'Hidden Tag', color='#ff0000')
        self.client.force_authenticate(self.user)
        resp = self.client.get('/api/v1/tags/')
        names = {t['name'] for t in resp.data}
        self.assertNotIn('Hidden Tag', names)

    def test_create_tag_accepts_valid_hex_colors(self):
        self.client.force_authenticate(self.user)
        for index, color in enumerate(['#ef4444', '#6366F1']):
            with self.subTest(color=color):
                resp = self.client.post(
                    '/api/v1/tags/',
                    {'name': f'Valid Color {index}', 'color': color},
                    format='json',
                )
                self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
                self.assertEqual(resp.data['color'], color)

    def test_update_tag_accepts_valid_hex_colors(self):
        tag = _make_tag(self.org, 'Update Valid Color', color='#000000')
        self.client.force_authenticate(self.user)
        for color in ['#ef4444', '#6366F1']:
            with self.subTest(color=color):
                resp = self.client.patch(
                    f'/api/v1/tags/{tag.id}/', {'color': color}, format='json'
                )
                self.assertEqual(resp.status_code, status.HTTP_200_OK)
                self.assertEqual(resp.data['color'], color)
                tag.refresh_from_db()
                self.assertEqual(tag.color, color)

    def test_create_tag_rejects_invalid_colors(self):
        self.client.force_authenticate(self.user)
        invalid_colors = [
            'ef4444',      # missing #
            '#fff',        # 3-digit
            '#12345',      # 5-digit
            '#zzzzzz',     # non-hex
            'red',         # CSS-like text
            'rgb(0,0,0)',  # CSS-like text
            '',            # empty
            '#6366f1\n',   # trailing newline
            ' #6366f1',    # leading space
            '#6366f1 ',    # trailing space
        ]
        for index, color in enumerate(invalid_colors):
            with self.subTest(color=color):
                resp = self.client.post(
                    '/api/v1/tags/',
                    {'name': f'Invalid Color {index}', 'color': color},
                    format='json',
                )
                self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('color', resp.data)
        self.assertEqual(Tag.objects.filter(organization=self.org).count(), 0)

    def test_update_tag_rejects_invalid_colors(self):
        tag = _make_tag(self.org, 'Keep Color', color='#6366f1')
        self.client.force_authenticate(self.user)
        invalid_colors = [
            'ef4444',      # missing #
            '#fff',        # 3-digit
            '#12345',      # 5-digit
            '#zzzzzz',     # non-hex
            'red',         # CSS-like text
            'rgb(0,0,0)',  # CSS-like text
            '',            # empty
            '#6366f1\n',   # trailing newline
            ' #6366f1',    # leading space
            '#6366f1 ',    # trailing space
        ]
        for color in invalid_colors:
            with self.subTest(color=color):
                resp = self.client.patch(
                    f'/api/v1/tags/{tag.id}/', {'color': color}, format='json'
                )
                self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('color', resp.data)
                tag.refresh_from_db()
                self.assertEqual(tag.color, '#6366f1')


class LeadTagAssignTests(APITestCase):
    """POST /api/v1/leads/{id}/tags/ should reconcile the lead's tag set."""

    def setUp(self):
        self.org = Organization.objects.create(name='Tag Assign Org')
        self.user = _make_user(self.org, email='tagger@example.com')
        self.lead = _make_lead(self.org, 'tagged@example.com')
        self.tag_a = _make_tag(self.org, 'Tier A', color='#3b82f6')
        self.tag_b = _make_tag(self.org, 'Tier B', color='#10b981')
        self.tag_c = _make_tag(self.org, 'Tier C', color='#f59e0b')

    def _url(self):
        return f'/api/v1/leads/{self.lead.id}/tags/'

    def test_assign_tags_to_lead(self):
        self.client.force_authenticate(self.user)
        resp = self.client.post(
            self._url(),
            {'tag_ids': [str(self.tag_a.id), str(self.tag_b.id)]},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        names = {t['name'] for t in resp.data}
        self.assertEqual(names, {'Tier A', 'Tier B'})
        self.assertEqual(LeadTag.objects.filter(lead=self.lead).count(), 2)

    def test_reassign_tags_replaces_previous_set(self):
        # Pre-assign tag_a
        LeadTag.objects.create(lead=self.lead, tag=self.tag_a, organization=self.org)
        self.client.force_authenticate(self.user)
        # Now assign only tag_c — tag_a should be removed
        resp = self.client.post(
            self._url(),
            {'tag_ids': [str(self.tag_c.id)]},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        names = {t['name'] for t in resp.data}
        self.assertEqual(names, {'Tier C'})
        self.assertFalse(LeadTag.objects.filter(lead=self.lead, tag=self.tag_a).exists())

    def test_assign_empty_list_removes_all_tags(self):
        LeadTag.objects.create(lead=self.lead, tag=self.tag_a, organization=self.org)
        self.client.force_authenticate(self.user)
        resp = self.client.post(self._url(), {'tag_ids': []}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(LeadTag.objects.filter(lead=self.lead).count(), 0)

    def test_assign_tags_from_other_org_are_silently_ignored(self):
        other_org = Organization.objects.create(name='Other')
        foreign_tag = _make_tag(other_org, 'Foreign')
        self.client.force_authenticate(self.user)
        resp = self.client.post(
            self._url(),
            {'tag_ids': [str(foreign_tag.id)]},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(LeadTag.objects.filter(lead=self.lead).count(), 0)

    def test_assign_tags_invalid_body_returns_400(self):
        self.client.force_authenticate(self.user)
        resp = self.client.post(self._url(), {'tag_ids': 'not-a-list'}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_assign_tags_invalid_uuid_returns_400_and_keeps_tags(self):
        LeadTag.objects.create(lead=self.lead, tag=self.tag_a, organization=self.org)
        self.client.force_authenticate(self.user)
        resp = self.client.post(
            self._url(),
            {'tag_ids': [str(self.tag_b.id), 'not-a-uuid']},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            list(LeadTag.objects.filter(lead=self.lead).values_list('tag_id', flat=True)),
            [self.tag_a.id],
        )

    def test_lead_serializer_returns_tag_colors(self):
        LeadTag.objects.create(lead=self.lead, tag=self.tag_a, organization=self.org)
        self.client.force_authenticate(self.user)
        resp = self.client.get(f'/api/v1/leads/{self.lead.id}/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        tags = resp.data['tags']
        self.assertEqual(len(tags), 1)
        self.assertEqual(tags[0]['color'], '#3b82f6')


class LeadFilterTests(APITestCase):
    """GET /api/v1/leads/ with filter query params (Issue #244)."""

    def setUp(self):
        self.org = Organization.objects.create(name='Filter Org')
        self.user = _make_user(self.org, email='filter@example.com')
        self.tag_vip = _make_tag(self.org, 'VIP', color='#6366f1')
        self.tag_cold = _make_tag(self.org, 'Cold', color='#64748b')

        self.lead_active = _make_lead(self.org, 'active@example.com', global_unsubscribe=False)
        self.lead_unsub = _make_lead(self.org, 'unsub@example.com', global_unsubscribe=True)
        self.lead_vip = _make_lead(self.org, 'vip@example.com', global_unsubscribe=False)
        self.lead_cold = _make_lead(self.org, 'cold@example.com', global_unsubscribe=False)

        LeadTag.objects.create(lead=self.lead_vip, tag=self.tag_vip, organization=self.org)
        LeadTag.objects.create(lead=self.lead_cold, tag=self.tag_cold, organization=self.org)

    def _get(self, **params):
        self.client.force_authenticate(self.user)
        return self.client.get('/api/v1/leads/', params)

    def test_filter_by_status_active(self):
        resp = self._get(status='active')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        emails = {l['email'] for l in resp.data}
        self.assertNotIn('unsub@example.com', emails)
        self.assertIn('active@example.com', emails)

    def test_filter_by_status_unsubscribed(self):
        resp = self._get(status='unsubscribed')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        emails = {l['email'] for l in resp.data}
        self.assertIn('unsub@example.com', emails)
        self.assertNotIn('active@example.com', emails)

    def test_filter_by_single_tag(self):
        resp = self._get(tags=str(self.tag_vip.id))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        emails = {l['email'] for l in resp.data}
        self.assertIn('vip@example.com', emails)
        self.assertNotIn('cold@example.com', emails)
        self.assertNotIn('active@example.com', emails)

    def test_filter_by_multiple_tags_returns_leads_with_all_tags(self):
        # Assign both tags to lead_vip so it qualifies for both
        LeadTag.objects.create(lead=self.lead_vip, tag=self.tag_cold, organization=self.org)
        resp = self._get(tags=f'{self.tag_vip.id},{self.tag_cold.id}')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        emails = {l['email'] for l in resp.data}
        # lead_vip has both tags — should appear
        self.assertIn('vip@example.com', emails)
        # lead_cold only has tag_cold — should NOT appear (missing tag_vip)
        self.assertNotIn('cold@example.com', emails)

    def test_filter_by_created_after(self):
        resp = self._get(created_after='1970-01-01')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        # All leads were created after 1970; all should be returned
        self.assertGreaterEqual(len(resp.data), 4)

    def test_filter_by_created_before_far_future(self):
        resp = self._get(created_before='2099-12-31')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(resp.data), 4)

    def test_combined_tag_and_status_filter(self):
        resp = self._get(tags=str(self.tag_vip.id), status='active')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        emails = {l['email'] for l in resp.data}
        self.assertIn('vip@example.com', emails)
        self.assertNotIn('unsub@example.com', emails)
        self.assertNotIn('cold@example.com', emails)

    def test_no_filter_returns_all_org_leads(self):
        resp = self._get()
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp.data), 4)

    def test_filter_does_not_leak_other_org_leads(self):
        other_org = Organization.objects.create(name='Spy Org')
        _make_lead(other_org, 'spy@example.com')
        resp = self._get()
        emails = {l['email'] for l in resp.data}
        self.assertNotIn('spy@example.com', emails)

    def test_filter_by_valid_random_tag_uuid_returns_200(self):
        resp = self._get(tags=str(uuid.uuid4()))
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data, [])

    def test_filter_by_invalid_tag_uuid_returns_400(self):
        resp = self._get(tags='not-a-uuid')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('tags', resp.data)

    def test_filter_by_mixed_valid_and_invalid_tag_uuids_returns_400(self):
        resp = self._get(tags=f'{uuid.uuid4()},not-a-uuid')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('tags', resp.data)

    def test_filter_by_invalid_created_after_returns_400(self):
        for bad_date in ('2026-99-99', 'not-a-date'):
            with self.subTest(bad_date=bad_date):
                resp = self._get(created_after=bad_date)
                self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('created_after', resp.data)

    def test_filter_by_invalid_created_before_returns_400(self):
        for bad_date in ('2026-13-01', 'invalid'):
            with self.subTest(bad_date=bad_date):
                resp = self._get(created_before=bad_date)
                self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('created_before', resp.data)

    def test_filter_by_valid_date_range(self):
        today = timezone.localdate()
        resp = self._get(
            created_after=(today - timedelta(days=1)).isoformat(),
            created_before=today.isoformat(),
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp.data), 4)

        empty_resp = self._get(created_after=(today + timedelta(days=1)).isoformat())
        self.assertEqual(empty_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(empty_resp.data, [])


    def test_safe_ordering_fields(self):
        for field in ('created_at', 'score', 'email', 'first_name', 'company'):
            for prefix in ('', '-'):
                with self.subTest(field=field, prefix=prefix):
                    ordering = prefix + field
                    expected = list(Lead.objects.filter(organization=self.org)
                                    .order_by(ordering, 'pk').values_list('pk', flat=True))
                    response = self._get(ordering=ordering)
                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    self.assertEqual([str(item['id']) for item in response.data],
                                     [str(pk) for pk in expected])

    def test_invalid_ordering_returns_400(self):
        for field in ('password', 'organization__name', '--score', 'email,score'):
            with self.subTest(field=field):
                response = self._get(ordering=field)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('ordering', response.data)

    def test_blank_ordering_uses_default_created_at_order(self):
        expected = list(
            Lead.objects.filter(organization=self.org)
            .order_by('-created_at', 'pk')
            .values_list('pk', flat=True)
        )
        for blank in ('', '   '):
            with self.subTest(ordering=blank):
                response = self._get(ordering=blank)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    [str(item['id']) for item in response.data],
                    [str(pk) for pk in expected],
                )

    def test_multi_tag_ordering_query_count(self):
        LeadTag.objects.create(lead=self.lead_vip, tag=self.tag_cold, organization=self.org)
        params = {'tags': f'{self.tag_vip.id},{self.tag_cold.id}', 'ordering': 'email'}
        with CaptureQueriesContext(connection) as queries:
            response = self._get(**params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([item['email'] for item in response.data], ['vip@example.com'])
        baseline = len(queries.captured_queries)
        expected = ['vip@example.com']
        for index in range(10):
            email = f'matching{index}@example.com'
            lead = _make_lead(self.org, email)
            expected.append(email)
            for tag in (self.tag_vip, self.tag_cold):
                LeadTag.objects.create(lead=lead, tag=tag, organization=self.org)
        with self.assertNumQueries(baseline):
            response = self._get(**params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([item['email'] for item in response.data], sorted(expected))


class LeadDataIntegrityTests(APITestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='Integrity Org')
        self.user = _make_user(self.org)
        self.client.force_authenticate(self.user)

    def test_lead_creation_trims_string_fields(self):
        lead = Lead.objects.create(
            organization=self.org,
            email='  trim@example.com  ',
            first_name='  Priyanshi  ',
            last_name='  Yadav  ',
            company='  Example Inc  ',
            phone='  1234567890  ',
            linkedin_url='  https://example.com/profile  ',
        )

        self.assertEqual(lead.email, 'trim@example.com')
        self.assertEqual(lead.first_name, 'Priyanshi')
        self.assertEqual(lead.last_name, 'Yadav')
        self.assertEqual(lead.company, 'Example Inc')
        self.assertEqual(lead.phone, '1234567890')
        self.assertEqual(lead.linkedin_url, 'https://example.com/profile')

    def test_lead_update_trims_string_fields(self):
        lead = _make_lead(self.org, 'update@example.com')
        lead.first_name = '  Updated  '
        lead.company = '  Updated Company  '
        lead.save()
        lead.refresh_from_db()

        self.assertEqual(lead.first_name, 'Updated')
        self.assertEqual(lead.company, 'Updated Company')

    def test_blocked_domains_rejected_on_create_and_update(self):
        BlockedDomain.objects.create(organization=self.org, domain='blocked.com')
        BlockedDomain.objects.create(organization=self.org, domain='xn--strae-oqa.de')
        lead = _make_lead(self.org, 'original@example.com', company='Original')

        for domain in (
            'blocked.com', 'UPPER.BLOCKED.COM', 'Mail.Blocked.com',
            'a.b.blocked.com', 'straße.de', 'xn--strae-oqa.de',
        ):
            with self.subTest(method='POST', domain=domain):
                email = f'new@{domain}'
                response = self.client.post('/api/v1/leads/', {'email': email}, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data['email'], ['Blocked domain'])
                self.assertFalse(Lead.objects.filter(organization=self.org, email=email).exists())

            with self.subTest(method='PATCH', domain=domain):
                response = self.client.patch(
                    f'/api/v1/leads/{lead.id}/',
                    {'email': f'change@{domain}', 'company': 'Changed'},
                    format='json',
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data['email'], ['Blocked domain'])
                lead.refresh_from_db()
                self.assertEqual((lead.email, lead.company), ('original@example.com', 'Original'))

    def test_domain_blocking_respects_labels_and_organization(self):
        BlockedDomain.objects.create(organization=self.org, domain='blocked.com')
        other = Organization.objects.create(name='Other Org')
        BlockedDomain.objects.create(organization=other, domain='allowed.com')

        for email in ('one@notblocked.com', 'two@allowed.com'):
            with self.subTest(email=email):
                response = self.client.post('/api/v1/leads/', {'email': email}, format='json')
                self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_patch_allows_omitted_or_unchanged_email_on_a_blocked_domain(self):
        lead = _make_lead(self.org, 'old@blocked.com')
        BlockedDomain.objects.create(organization=self.org, domain='blocked.com')
        for payload in (
            {'company': 'Updated'},
            {'company': 'Edited via form', 'email': lead.email},
        ):
            with self.subTest(payload=payload):
                response = self.client.patch(f'/api/v1/leads/{lead.id}/', payload, format='json')
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                lead.refresh_from_db()
                self.assertEqual(lead.email, 'old@blocked.com')
                self.assertEqual(lead.company, payload['company'])

    def test_invalid_email_still_uses_field_validation(self):
        BlockedDomain.objects.create(organization=self.org, domain='blocked.com')
        response = self.client.post('/api/v1/leads/', {'email': '@blocked.com'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data['email'], ['Enter a valid email address.'])

    def test_creating_duplicate_lead_returns_400_instead_of_500(self):
        _make_lead(self.org, 'Dana@Example.com')

        resp = self.client.post('/api/v1/leads/', {'email': 'dana@example.com'}, format='json')

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('email', resp.data)
        self.assertEqual(Lead.objects.filter(organization=self.org).count(), 1)

    def test_same_email_is_allowed_in_another_organization(self):
        _make_lead(Organization.objects.create(name='Other Org'), 'dana@example.com')

        resp = self.client.post('/api/v1/leads/', {'email': 'dana@example.com'}, format='json')

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)

    def test_updating_a_lead_does_not_conflict_with_itself(self):
        lead = _make_lead(self.org, 'dana@example.com')

        resp = self.client.patch(
            f'/api/v1/leads/{lead.id}/', {'email': 'dana@example.com', 'company': 'Acme'}, format='json'
        )

        self.assertEqual(resp.status_code, status.HTTP_200_OK)

    def test_creating_duplicate_tag_returns_400_instead_of_500(self):
        _make_tag(self.org, 'VIP')

        resp = self.client.post('/api/v1/tags/', {'name': 'vip'}, format='json')

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('name', resp.data)

    def test_csv_upload_accepts_windows_1252_files(self):
        content = 'email,first_name,company\njose@example.com,José,Café Ltd\n'.encode('cp1252')
        upload = SimpleUploadedFile('excel-export.csv', content, content_type='text/csv')

        resp = self.client.post('/api/v1/leads/import_csv/', {'file': upload}, format='multipart')

        self.assertEqual(resp.status_code, status.HTTP_202_ACCEPTED)
        lead = Lead.objects.get(organization=self.org, email='jose@example.com')
        self.assertEqual(lead.first_name, 'José')
        self.assertEqual(lead.company, 'Café Ltd')

    def test_csv_upload_rejects_oversized_files(self):
        upload = SimpleUploadedFile('big.csv', b'email\nsomeone@example.com\n', content_type='text/csv')

        with patch('leads.views.MAX_CSV_IMPORT_BYTES', 10):
            resp = self.client.post('/api/v1/leads/import_csv/', {'file': upload}, format='multipart')

        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(LeadImportJob.objects.filter(organization=self.org).exists())

    def test_csv_import_updates_existing_lead_regardless_of_email_case(self):
        _make_lead(self.org, 'dana@example.com', first_name='Old')

        import_leads_from_csv('email,first_name\nDANA@Example.com,New\n', str(self.org.id))

        leads = Lead.objects.filter(organization=self.org)
        self.assertEqual(leads.count(), 1)
        self.assertEqual(leads.get().first_name, 'New')

    def test_listing_leads_does_not_query_tags_once_per_lead(self):
        tag = _make_tag(self.org, 'VIP')

        def add_tagged_leads(prefix, count):
            for index in range(count):
                lead = _make_lead(self.org, f'{prefix}{index}@example.com')
                LeadTag.objects.create(organization=self.org, lead=lead, tag=tag)

        def count_list_queries():
            with CaptureQueriesContext(connection) as queries:
                resp = self.client.get('/api/v1/leads/')
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            return len(queries.captured_queries)

        add_tagged_leads('first', 2)
        baseline = count_list_queries()
        add_tagged_leads('more', 5)

        self.assertEqual(count_list_queries(), baseline)


class LeadNameCapitalizationTests(APITestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='Name Org')
        self.user = _make_user(self.org, email='names@example.com')
        self.client.force_authenticate(self.user)

    def test_lowercase_names_are_capitalized_on_create(self):
        lead = _make_lead(self.org, 'john@example.com', first_name='john', last_name='smith')

        lead.refresh_from_db()
        self.assertEqual(lead.first_name, 'John')
        self.assertEqual(lead.last_name, 'Smith')

    def test_each_name_part_is_capitalized(self):
        lead = _make_lead(self.org, 'mj@example.com', first_name='mary-jane', last_name="o'neil van dyke")

        self.assertEqual(lead.first_name, 'Mary-Jane')
        self.assertEqual(lead.last_name, "O'Neil Van Dyke")

    def test_unicode_apostrophes_and_hyphens_separate_name_parts(self):
        lead = _make_lead(self.org, 'uni@example.com', first_name='mary‑jane', last_name='o’neil')

        self.assertEqual(lead.first_name, 'Mary‑Jane')
        self.assertEqual(lead.last_name, 'O’Neil')

    def test_other_punctuation_separates_name_parts(self):
        lead = _make_lead(self.org, 'punct@example.com', first_name='j.r.', last_name='anne/marie oʼneil')

        self.assertEqual(lead.first_name, 'J.R.')
        self.assertEqual(lead.last_name, 'Anne/Marie OʼNeil')

    def test_combining_accents_stay_inside_name_part(self):
        lead = _make_lead(self.org, 'jose@example.com', first_name='jóse', last_name='garcía-lópez')

        self.assertEqual(lead.first_name, 'Jóse')
        self.assertEqual(lead.last_name, 'García-López')

    def test_combining_marks_outside_latin_ranges_stay_inside_name_part(self):
        # U+0483 (Cyrillic titlo) is a combining mark outside the U+0300 block.
        lead = _make_lead(self.org, 'cyr@example.com', first_name='а҃б')

        self.assertEqual(lead.first_name, 'А҃б')

    def test_capitalization_never_makes_a_name_longer(self):
        # "ß".upper() is "SS"; uppercasing it would push a 100-char name past max_length.
        long_name = 'ß' + 'a' * 99
        lead = _make_lead(self.org, 'long@example.com', first_name=long_name, last_name='ŉoel')

        lead.refresh_from_db()
        self.assertEqual(lead.first_name, long_name)
        self.assertEqual(len(lead.first_name), Lead._meta.get_field('first_name').max_length)
        self.assertEqual(lead.last_name, 'ŉoel')

    def test_capitalize_name_keeps_length_for_every_character(self):
        from leads.models import capitalize_name

        for codepoint in range(0x10000):
            char = chr(codepoint)
            if char.isalnum() and char == char.lower():
                self.assertEqual(len(capitalize_name(char)), 1, msg=f'U+{codepoint:04X}')

    def test_names_with_existing_capitals_are_left_alone(self):
        lead = _make_lead(self.org, 'mc@example.com', first_name='DeShawn', last_name='McDonald')

        self.assertEqual(lead.first_name, 'DeShawn')
        self.assertEqual(lead.last_name, 'McDonald')

    def test_empty_and_missing_names_are_unchanged(self):
        lead = _make_lead(self.org, 'blank@example.com', first_name='', last_name=None)

        self.assertEqual(lead.first_name, '')
        self.assertIsNone(lead.last_name)

    def test_names_are_capitalized_when_created_through_the_api(self):
        resp = self.client.post(
            '/api/v1/leads/',
            {'email': 'api@example.com', 'first_name': 'ana', 'last_name': 'lopez'},
            format='json',
        )

        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resp.data['first_name'], 'Ana')
        self.assertEqual(resp.data['last_name'], 'Lopez')

    def test_names_are_capitalized_on_csv_import(self):
        import_leads_from_csv('email,first_name,last_name\nlee@example.com,lee, chen \n', str(self.org.id))

        lead = Lead.objects.get(organization=self.org, email='lee@example.com')
        self.assertEqual(lead.first_name, 'Lee')
        self.assertEqual(lead.last_name, 'Chen')


class LeadScrapeTests(APITestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        from tenants.models import Organization
        User = get_user_model()
        self.org = Organization.objects.create(name='Scrape Org')
        self.other_org = Organization.objects.create(name='Other Org')
        self.user = User.objects.create_user(
            email='scraper@example.com',
            password='password123',
            organization=self.org,
            role='MANAGER',
            is_email_verified=True,
        )
        self.member = User.objects.create_user(
            email='scraper-member@example.com',
            password='password123',
            organization=self.org,
            role='MEMBER',
            is_email_verified=True,
        )
        self.client.force_authenticate(user=self.user)

    def test_scrape_start_requires_org_manager(self):
        self.client.force_authenticate(user=self.member)
        res = self.client.post(
            '/api/v1/leads/scrape/',
            {'query': 'Dentists', 'limit': 10},
            format='json',
        )
        self.assertEqual(res.status_code, 403)

    def test_robots_check_uses_timeout_and_fails_open(self):
        from unittest.mock import MagicMock, patch
        import requests
        from leads.tasks import _is_allowed_by_robots

        with patch('requests.get', side_effect=requests.Timeout('timed out')) as mock_get:
            self.assertTrue(_is_allowed_by_robots('https://example.com/search'))
            mock_get.assert_called_once()
            self.assertEqual(mock_get.call_args.kwargs.get('timeout'), 5)

        resp = MagicMock(status_code=200, text='User-agent: *\nDisallow: /private\n')
        with patch('requests.get', return_value=resp):
            self.assertFalse(_is_allowed_by_robots('https://example.com/private/page'))
            self.assertTrue(_is_allowed_by_robots('https://example.com/public/page'))

        for status_code in (401, 403):
            with patch('requests.get', return_value=MagicMock(status_code=status_code, text='')):
                self.assertFalse(_is_allowed_by_robots('https://example.com/public/page'))

    @override_settings(GEMINI_API_KEY='server-key')
    def test_extract_leads_returns_empty_on_malformed_json(self):
        from unittest.mock import MagicMock, patch
        from leads.tasks import _extract_leads_with_gemini

        with patch('leads.tasks.generate_text', return_value='not-valid-json {{{'):
            result = _extract_leads_with_gemini('<p>Hello world</p>', 'dentists', organization=self.org)
        self.assertEqual(result, [])

    @override_settings(GEMINI_API_KEY='server-key')
    def test_scrape_leads_task_preserves_mixed_case_names(self):
        from unittest.mock import patch
        from leads.models import Lead, LeadScrapeJob
        from leads.tasks import scrape_leads_task

        job = LeadScrapeJob.objects.create(
            organization=self.org,
            query='mixed case test',
            sources=['yellowpages'],
            limit=10,
        )
        extracted = [
            {'first_name': 'john', 'last_name': 'doe', 'email': 'john@case.test', 'company': 'Acme'},
            {'first_name': 'DeShawn', 'last_name': 'McDonald', 'email': 'deshawn@case.test', 'company': 'Beta'},
        ]
        with patch('leads.tasks._is_allowed_by_robots', return_value=True), \
             patch('leads.tasks._fetch_page_html', return_value='<html>ok</html>'), \
             patch('leads.tasks._extract_leads_with_gemini', return_value=extracted):
            count = scrape_leads_task(job.id)
        self.assertEqual(count, 2)
        john = Lead.objects.get(organization=self.org, email='john@case.test')
        deshawn = Lead.objects.get(organization=self.org, email='deshawn@case.test')
        self.assertEqual((john.first_name, john.last_name), ('John', 'Doe'))
        self.assertEqual((deshawn.first_name, deshawn.last_name), ('DeShawn', 'McDonald'))

    def test_scrape_gemini_key_precedence(self):
        from leads.tasks import _extract_leads_with_gemini

        for workspace, server, expected in [
            (' workspace ', '', 'workspace'),
            ('workspace', 'server', 'workspace'),
            ('  ', ' server ', 'server'),
            (None, 'server', 'server'),
        ]:
            with self.subTest(workspace=workspace, server=server), self.settings(
                GEMINI_API_KEY=server, GEMINI_MODEL='test-model',
            ), patch('leads.tasks.generate_text', return_value='[{"email":"a@example.org"}]') as generate:
                self.org.gemini_api_key = workspace
                result = _extract_leads_with_gemini('<p>Acme</p>', 'Acme', self.org)
                self.assertEqual(generate.call_args.args[:2], (expected, 'test-model'))
                self.assertTrue(generate.call_args.kwargs['json_response'])
                self.assertEqual(result, [{'email': 'a@example.org'}])

    @override_settings(GEMINI_API_KEY='')
    def test_unconfigured_or_disabled_scraping_never_queues(self):
        from leads.models import LeadScrapeJob
        from leads.tasks import ScrapeConfigurationError, _extract_leads_with_gemini

        for enabled, key, detail in [(True, ' ', 'Gemini API key'), (False, 'tenant-key', 'disabled')]:
            with self.subTest(enabled=enabled), patch('leads.tasks.scrape_leads_task.delay') as delay, patch(
                'leads.tasks.generate_text',
            ) as configure:
                self.org.enable_ai_personalization = enabled
                self.org.gemini_api_key = key
                self.org.save()
                with self.assertRaisesRegex(ScrapeConfigurationError, detail):
                    _extract_leads_with_gemini('<p>Acme</p>', 'Acme', self.org)
                response = self.client.post(
                    '/api/v1/leads/scrape/', {'query': 'Software startups', 'limit': 25}, format='json',
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn(detail, response.data['detail'])
                self.assertFalse(LeadScrapeJob.objects.filter(organization=self.org).exists())
                delay.assert_not_called()
                configure.assert_not_called()

    @override_settings(GEMINI_API_KEY='')
    def test_scrape_task_rechecks_configuration_before_navigation(self):
        from leads.models import LeadScrapeJob
        from leads.tasks import ScrapeConfigurationError, scrape_leads_task

        job = LeadScrapeJob.objects.create(organization=self.org, query='Acme')
        with patch('leads.tasks._fetch_page_html') as fetch:
            with self.assertRaises(ScrapeConfigurationError):
                scrape_leads_task(str(job.id))
        fetch.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, 'FAILED')
        self.assertIn('Gemini API key', job.error_message)

    @override_settings(GEMINI_API_KEY='server-secret')
    def test_scrape_provider_error_does_not_expose_credentials(self):
        from leads.tasks import _extract_leads_with_gemini

        with patch('google.generativeai.configure', side_effect=ValueError('server-secret')):
            with self.assertRaises(RuntimeError) as error:
                _extract_leads_with_gemini('<p>Acme</p>', 'Acme', self.org)
        self.assertNotIn('server-secret', str(error.exception))

    @override_settings(GEMINI_API_KEY='')
    def test_start_scrape_job_and_status_and_history(self):
        self.org.gemini_api_key = 'workspace-key'
        self.org.save(update_fields=['gemini_api_key'])
        from unittest.mock import patch
        from leads.models import LeadScrapeJob

        with patch('leads.tasks.scrape_leads_task.delay') as mocked_delay:
            res = self.client.post(
                '/api/v1/leads/scrape/',
                {'query': 'Software startups in Austin', 'limit': 25, 'sources': ['yellowpages']},
                format='json',
            )
        self.assertEqual(res.status_code, 202)
        job_id = res.data['id']
        mocked_delay.assert_called_once_with(job_id)

        status_res = self.client.get(f'/api/v1/leads/scrape/{job_id}/status/')
        self.assertEqual(status_res.status_code, 200)
        self.assertEqual(status_res.data['query'], 'Software startups in Austin')

        history_res = self.client.get('/api/v1/leads/scrape/history/')
        self.assertEqual(history_res.status_code, 200)
        self.assertEqual(len(history_res.data), 1)

        # Tenant isolation: cannot view another org's job
        other_job = LeadScrapeJob.objects.create(organization=self.other_org, query='Other')
        iso_res = self.client.get(f'/api/v1/leads/scrape/{other_job.id}/status/')
        self.assertEqual(iso_res.status_code, 404)

    def test_scrape_rate_limits_and_max_limit(self):
        from leads.models import LeadScrapeJob

        # Max 200 leads validation
        res_max = self.client.post(
            '/api/v1/leads/scrape/',
            {'query': 'Dentists', 'limit': 201},
            format='json',
        )
        self.assertEqual(res_max.status_code, 400)

        # Concurrent job blocked
        LeadScrapeJob.objects.create(organization=self.org, query='Running', status='RUNNING')
        res_concurrent = self.client.post(
            '/api/v1/leads/scrape/',
            {'query': 'Plumbers', 'limit': 10},
            format='json',
        )
        self.assertEqual(res_concurrent.status_code, 429)

    @override_settings(GEMINI_API_KEY='server-key')
    def test_scrape_start_checks_for_active_jobs_after_locking_the_organization(self):
        from leads.models import LeadScrapeJob
        from tenants.models import Organization

        lock = Organization.objects.select_for_update

        def lock_after_competing_request(*args, **kwargs):
            # Another request commits its job while this one waits for the lock.
            LeadScrapeJob.objects.create(organization=self.org, query='Competing')
            return lock(*args, **kwargs)

        with patch('leads.tasks.scrape_leads_task.delay') as delay, \
             patch.object(Organization.objects, 'select_for_update', side_effect=lock_after_competing_request) as locked:
            response = self.client.post(
                '/api/v1/leads/scrape/', {'query': 'Dentists', 'limit': 10}, format='json',
            )

        locked.assert_called_once_with()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(LeadScrapeJob.objects.filter(organization=self.org).count(), 1)
        delay.assert_not_called()

    @override_settings(GEMINI_API_KEY='server-key')
    def test_scrape_start_enforces_cooldown_per_organization(self):
        from datetime import timedelta
        from django.utils import timezone
        from leads.models import LeadScrapeJob

        payload = {'query': 'Dentists', 'limit': 10}
        LeadScrapeJob.objects.create(organization=self.other_org, query='Other', status='RUNNING')
        job = LeadScrapeJob.objects.create(organization=self.org, query='Done', status='COMPLETED')
        with patch('leads.tasks.scrape_leads_task.delay') as delay:
            response = self.client.post('/api/v1/leads/scrape/', payload, format='json')
            self.assertEqual(response.status_code, 429)
            self.assertIn('5 minutes', response.data['detail'])
            delay.assert_not_called()

            LeadScrapeJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - timedelta(minutes=6))
            response = self.client.post('/api/v1/leads/scrape/', payload, format='json')
            self.assertEqual(response.status_code, 202)
            delay.assert_called_once_with(response.data['id'])

    @override_settings(GEMINI_API_KEY='server-key')
    def test_scrape_start_removes_duplicate_sources(self):
        from leads.models import LeadScrapeJob

        with patch('leads.tasks.scrape_leads_task.delay'):
            response = self.client.post(
                '/api/v1/leads/scrape/',
                {'query': 'Dentists', 'sources': ['web_search', 'yellowpages', 'web_search']},
                format='json',
            )
        self.assertEqual(response.status_code, 202)
        job = LeadScrapeJob.objects.get(organization=self.org)
        self.assertEqual(job.sources, ['web_search', 'yellowpages'])

    @override_settings(GEMINI_API_KEY='server-key')
    def test_scrape_leads_task_drops_invalid_linkedin_urls(self):
        from leads.models import Lead, LeadScrapeJob
        from leads.tasks import scrape_leads_task

        cases = {
            'ok@acme.com': ('https://www.linkedin.com/in/jane', 'https://www.linkedin.com/in/jane'),
            'space@acme.com': ('https://linkedin.com/in/jane doe', None),
            'userinfo@acme.com': ('https://linkedin.com@evil.example/in/jane', None),
            'port@acme.com': ('https://linkedin.com:99999/in/jane', None),
            'nohost@acme.com': ('https://', None),
        }
        job = LeadScrapeJob.objects.create(organization=self.org, query='Acme', sources=['yellowpages'])
        extracted = [{'email': email, 'linkedin_url': raw} for email, (raw, _) in cases.items()]
        with patch('leads.tasks._is_allowed_by_robots', return_value=True), \
             patch('leads.tasks._fetch_page_html', return_value='<html>ok</html>'), \
             patch('leads.tasks._extract_leads_with_gemini', return_value=extracted):
            self.assertEqual(scrape_leads_task(str(job.id)), len(cases))
        saved = dict(Lead.objects.filter(organization=self.org).values_list('email', 'linkedin_url'))
        self.assertEqual(saved, {email: expected for email, (_, expected) in cases.items()})

    @override_settings(GEMINI_API_KEY='server-key')
    def test_scrape_leads_task_hides_unexpected_error_details(self):
        from leads.models import LeadScrapeJob
        from leads.tasks import SCRAPE_FAILED_MESSAGE, scrape_leads_task

        job = LeadScrapeJob.objects.create(organization=self.org, query='Acme', sources=['yellowpages'])
        with patch('leads.tasks._build_source_urls', side_effect=RuntimeError('db.internal:5432 refused')):
            with self.assertRaises(RuntimeError):
                scrape_leads_task(str(job.id))
        job.refresh_from_db()
        self.assertEqual(job.status, 'FAILED')
        self.assertEqual(job.error_message, SCRAPE_FAILED_MESSAGE)

    @override_settings(GEMINI_API_KEY='server-key')
    def test_scrape_leads_task_deduplicates_and_inserts(self):
        from unittest.mock import patch
        from leads.models import Lead, LeadScrapeJob
        from leads.tasks import scrape_leads_task

        Lead.objects.create(organization=self.org, email='existing@acme.com', first_name='Old')
        job = LeadScrapeJob.objects.create(
            organization=self.org,
            query='Acme leads',
            limit=10,
            sources=['yellowpages'],
        )

        extracted_payload = [
            {'first_name': 'Old', 'last_name': 'Dup', 'email': 'existing@acme.com', 'company': 'Acme'},
            {'first_name': 'Jane', 'last_name': 'Doe', 'email': 'jane@acme.com', 'company': 'Acme', 'phone': '555-0100'},
        ]

        with patch('leads.tasks._is_allowed_by_robots', return_value=True), \
             patch('leads.tasks._fetch_page_html', return_value='<html><body>Acme</body></html>'), \
             patch('leads.tasks._extract_leads_with_gemini', return_value=extracted_payload) as extract:
            count = scrape_leads_task(str(job.id))
        extract.assert_called_once_with('<html><body>Acme</body></html>', job.query, organization=self.org)

        self.assertEqual(count, 1)
        job.refresh_from_db()
        self.assertEqual(job.status, 'COMPLETED')
        self.assertEqual(job.leads_found, 1)
        self.assertTrue(Lead.objects.filter(organization=self.org, email='jane@acme.com').exists())

    def test_ascii_hyphens_and_invalid_punycode_in_blocklist_checks(self):
        from leads.domain_blocking import email_domain_error, load_blocked_domains

        BlockedDomain.objects.create(organization=self.org, domain='blocked.com')
        BlockedDomain.objects.create(organization=self.org, domain='ab--cd.org')
        domains = load_blocked_domains(self.org)
        self.assertIsNone(email_domain_error('u@ab--cd.com', domains))
        self.assertEqual(email_domain_error('u@mail.ab--cd.org', domains), 'Blocked domain')
        self.assertEqual(email_domain_error('u@ab--cd.blocked.com', domains), 'Blocked domain')
        self.assertEqual(email_domain_error('u@xn--a.ab--cd.org', domains), 'Invalid email format')

    def test_scrape_leads_task_validates_fields_and_skips_blocked_domains(self):
        from unittest.mock import patch
        from leads.models import BlockedDomain, Lead, LeadScrapeJob
        from leads.tasks import scrape_leads_task

        blocked = BlockedDomain.objects.create(organization=self.org, domain='blocked.com')
        # Simulate a legacy row that predates model normalization.
        BlockedDomain.objects.filter(pk=blocked.pk).update(domain='BLOCKED.Com')
        BlockedDomain.objects.create(organization=self.org, domain='xn--strae-oqa.de')
        legacy = BlockedDomain.objects.create(organization=self.org, domain='xn--bcher-kva.example')
        BlockedDomain.objects.filter(pk=legacy.pk).update(domain='bücher.example')
        BlockedDomain.objects.create(organization=self.org, domain='xn--caf-dma.example')
        BlockedDomain.objects.create(organization=self.other_org, domain='valid.com')
        job = LeadScrapeJob.objects.create(
            organization=self.org,
            query='Tech leads',
            limit=10,
            sources=['yellowpages'],
        )

        long_linkedin = 'https://linkedin.com/in/' + ('a' * 300)
        extracted_payload = [
            {'first_name': 'bad', 'last_name': 'email', 'email': 'not-an-email', 'company': 'X'},
            {'email': 'user@mail.straße.de'},
            {'first_name': 'Bob', 'email': 'bob@shop.xn--bcher-kva.example'},
            {'first_name': 'Invalid', 'email': 'u@xn--a.blocked.com'},
            {'first_name': 'Jane', 'email': 'jane@café.example'},
            {'first_name': 'sub', 'last_name': 'blocked', 'email': 'user@mail.blocked.com', 'company': 'Blocked'},
            {
                'first_name': '  alice ',
                'last_name': "o'neil",
                'email': 'alice@valid.com',
                'company': '  Valid Co ',
                'phone': ' 555-1234 ',
                'linkedin_url': long_linkedin,
            },
            {
                'first_name': 'bob',
                'last_name': 'smith',
                'email': 'bob@valid.com',
                'linkedin_url': 'javascript:alert(1)',
            },
        ]

        with patch('leads.tasks.require_scrape_gemini_key', return_value='test-key'), \
             patch('leads.tasks._is_allowed_by_robots', return_value=True), \
             patch('leads.tasks._fetch_page_html', return_value='<html><body>Tech</body></html>'), \
             patch('leads.tasks._extract_leads_with_gemini', return_value=extracted_payload):
            count = scrape_leads_task(str(job.id))

        self.assertEqual(count, 2)
        alice = Lead.objects.get(organization=self.org, email='alice@valid.com')
        self.assertEqual(alice.first_name, 'Alice')
        self.assertEqual(alice.last_name, "O'Neil")
        self.assertEqual(alice.company, 'Valid Co')
        self.assertEqual(len(alice.linkedin_url), 255)

        bob = Lead.objects.get(organization=self.org, email='bob@valid.com')
        self.assertIsNone(bob.linkedin_url)
        self.assertFalse(Lead.objects.filter(organization=self.org, email='user@mail.blocked.com').exists())


class LeadExportCsvTests(APITestCase):
    export_url = '/api/v1/leads/export-csv/'
    expected_headers = [
        'Email',
        'First Name',
        'Last Name',
        'Company',
        'Phone',
        'LinkedIn URL',
        'Score',
        'Status',
        'Tags',
        'Created At',
    ]

    def setUp(self):
        self.org = Organization.objects.create(name='Export Org')
        self.other_org = Organization.objects.create(name='Other Export Org')
        self.user = _make_user(self.org, email='exporter@example.com')
        self.tag_vip = _make_tag(self.org, 'VIP')
        self.lead_active = _make_lead(
            self.org,
            'alice@example.com',
            first_name='Alice',
            last_name='Smith',
            company='Acme Corp',
            phone='5551234',
            linkedin_url='https://linkedin.com/in/alice',
            score=42,
            global_unsubscribe=False,
        )
        LeadTag.objects.create(lead=self.lead_active, tag=self.tag_vip, organization=self.org)
        self.lead_unsub = _make_lead(
            self.org,
            'bob@example.com',
            first_name='Bob',
            last_name='Jones',
            company='Beta Inc',
            global_unsubscribe=True,
        )
        self.other_lead = _make_lead(
            self.other_org,
            'secret@other.example.com',
            first_name='Other',
            last_name='Tenant',
        )

    @staticmethod
    def _parse_csv(response):
        content = response.content.decode('utf-8')
        return list(csv.reader(io.StringIO(content)))

    def test_authenticated_user_can_export_leads_with_headers_and_metadata(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(self.export_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response['Content-Type'], 'text/csv; charset=utf-8')
        self.assertEqual(response['Content-Disposition'], 'attachment; filename="Export Org_leads.csv"')

        rows = self._parse_csv(response)
        self.assertEqual(rows[0], self.expected_headers)
        self.assertEqual(len(rows), 3)

        by_email = {row[0]: row for row in rows[1:]}
        self.assertIn('alice@example.com', by_email)
        self.assertIn('bob@example.com', by_email)
        self.assertNotIn('secret@other.example.com', by_email)

        alice_row = by_email['alice@example.com']
        self.assertEqual(alice_row[1], 'Alice')
        self.assertEqual(alice_row[2], 'Smith')
        self.assertEqual(alice_row[3], 'Acme Corp')
        self.assertEqual(alice_row[4], '5551234')
        self.assertEqual(alice_row[5], 'https://linkedin.com/in/alice')
        self.assertEqual(alice_row[6], '42')
        self.assertEqual(alice_row[7], 'Active')
        self.assertEqual(alice_row[8], 'VIP')

        bob_row = by_email['bob@example.com']
        self.assertEqual(bob_row[7], 'Unsubscribed')

    def test_export_filename_strips_header_and_path_characters(self):
        self.client.force_authenticate(self.user)
        for raw, expected in (
            ('../Sales\\Team', 'SalesTeam_leads.csv'),
            ('Sales"\r\nX-Injected: yes', 'SalesX-Injected yes_leads.csv'),
            ('North\x01Region', 'NorthRegion_leads.csv'),
        ):
            with self.subTest(raw=raw):
                self.org.name = raw
                self.org.save(update_fields=['name'])
                response = self.client.get(self.export_url)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response['Content-Disposition'], f'attachment; filename="{expected}"')
                self.assertNotIn('X-Injected', response.headers)

    def test_export_filename_falls_back_when_name_is_empty_after_sanitizing(self):
        self.client.force_authenticate(self.user)
        self.org.name = '../\\"' + '\r\n'
        self.org.save(update_fields=['name'])
        with patch('leads.views.timezone.now', return_value=timezone.now()) as now:
            expected = now.return_value.strftime('%Y%m%d_%H%M%S')
            response = self.client.get(self.export_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response['Content-Disposition'], f'attachment; filename="leads_export_{expected}.csv"')

    def test_export_filename_is_bounded_and_ascii(self):
        from leads.views import _export_filename

        self.assertEqual(_export_filename('A' * 300), 'A' * 120 + '_leads.csv')
        self.assertEqual(_export_filename('Café Sales'), 'Caf Sales_leads.csv')

    def test_export_respects_filters(self):
        self.client.force_authenticate(self.user)

        active_resp = self.client.get(self.export_url, {'status': 'active'})
        active_rows = self._parse_csv(active_resp)
        self.assertEqual({row[0] for row in active_rows[1:]}, {'alice@example.com'})

        tag_resp = self.client.get(self.export_url, {'tags': str(self.tag_vip.id)})
        tag_rows = self._parse_csv(tag_resp)
        self.assertEqual({row[0] for row in tag_rows[1:]}, {'alice@example.com'})

    def test_export_respects_search_param(self):
        self.client.force_authenticate(self.user)
        for query, expected_emails in (
            ('Beta', {'bob@example.com'}),
            ('Alice Smith', {'alice@example.com'}),
            ('VIP', {'alice@example.com'}),
        ):
            with self.subTest(search=query):
                response = self.client.get(self.export_url, {'search': query})
                rows = self._parse_csv(response)
                self.assertEqual({row[0] for row in rows[1:]}, expected_emails)

    def test_export_enforces_organization_isolation(self):
        other_user = _make_user(self.other_org, email='other@example.com')
        self.client.force_authenticate(other_user)

        response = self.client.get(self.export_url)
        rows = self._parse_csv(response)
        emails = {row[0] for row in rows[1:]}
        self.assertEqual(emails, {'secret@other.example.com'})
        self.assertNotIn('alice@example.com', emails)
        self.assertNotIn('bob@example.com', emails)

    def test_export_sanitizes_formula_injection_values(self):
        from leads.views import sanitize_csv_cell

        payloads = {
            '=SUM(1,2)': "'=SUM(1,2)",
            '+1+2': "'+1+2",
            '-1-2': "'-1-2",
            '@SUM(A1)': "'@SUM(A1)",
            '\tcmd': "'\tcmd",
            '\rcmd': "'\rcmd",
            'Normal Value': 'Normal Value',
            None: '',
        }
        for raw, expected in payloads.items():
            with self.subTest(raw=raw):
                self.assertEqual(sanitize_csv_cell(raw), expected)

        _make_lead(
            self.org,
            'formula@example.com',
            first_name='=HYPERLINK("http://evil")',
            last_name='+cmd',
            company='-1+2',
            phone='@SUM(1,1)',
        )
        self.client.force_authenticate(self.user)
        response = self.client.get(self.export_url, {'search': 'formula@example.com'})
        rows = self._parse_csv(response)
        self.assertEqual(len(rows), 2)
        row = rows[1]
        self.assertEqual(row[1], '\'=HYPERLINK("http://evil")')
        self.assertEqual(row[2], "'+Cmd")
        self.assertEqual(row[3], "'-1+2")
        self.assertEqual(row[4], "'@SUM(1,1)")

        stored = Lead.objects.get(organization=self.org, email='formula@example.com')
        self.assertEqual(stored.first_name, '=HYPERLINK("http://evil")')
        self.assertEqual(stored.company, '-1+2')

    def test_export_handles_empty_result_set(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(self.export_url, {'search': 'nonexistent-lead-xyz'})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response['Content-Type'], 'text/csv; charset=utf-8')
        rows = self._parse_csv(response)
        self.assertEqual(rows, [self.expected_headers])

    def test_unauthenticated_user_cannot_export_csv(self):
        response = self.client.get(self.export_url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class LeadStatusValidationAndImportFilenameTests(APITestCase):
    def setUp(self):
        self.org = Organization.objects.create(name='Lead Validation Org')
        self.user = _make_user(self.org, email='validator@example.com')
        self.client.force_authenticate(self.user)
        self.active_lead = _make_lead(self.org, 'active@example.com', global_unsubscribe=False)
        self.unsub_lead = _make_lead(self.org, 'unsub@example.com', global_unsubscribe=True)

    def test_invalid_status_filter_returns_400_while_valid_and_empty_succeed(self):
        resp_all = self.client.get('/api/v1/leads/')
        self.assertEqual(resp_all.status_code, status.HTTP_200_OK)

        resp_active = self.client.get('/api/v1/leads/', {'status': 'active'})
        self.assertEqual(resp_active.status_code, status.HTTP_200_OK)
        active_items = resp_active.data['results'] if isinstance(resp_active.data, dict) else resp_active.data
        emails_active = {item['email'] for item in active_items}
        self.assertEqual(emails_active, {'active@example.com'})

        resp_unsub = self.client.get('/api/v1/leads/', {'status': 'unsubscribed'})
        self.assertEqual(resp_unsub.status_code, status.HTTP_200_OK)
        unsub_items = resp_unsub.data['results'] if isinstance(resp_unsub.data, dict) else resp_unsub.data
        emails_unsub = {item['email'] for item in unsub_items}
        self.assertEqual(emails_unsub, {'unsub@example.com'})

        resp_invalid = self.client.get('/api/v1/leads/', {'status': 'bogus'})
        self.assertEqual(resp_invalid.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('status', resp_invalid.data)

    @patch('leads.tasks.import_leads_from_csv.delay')
    def test_import_csv_strips_paths_and_truncates_long_filename(self, mock_delay):
        csv_bytes = b'email,first_name\nnewlead@example.com,New\n'

        upload_path = SimpleUploadedFile('../../secret/dir/contacts.csv', csv_bytes, content_type='text/csv')
        resp_path = self.client.post('/api/v1/leads/import_csv/', {'file': upload_path}, format='multipart')
        self.assertEqual(resp_path.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(resp_path.data['filename'], 'contacts.csv')
        job_path = LeadImportJob.objects.get(id=resp_path.data['job_id'])
        self.assertEqual(job_path.filename, 'contacts.csv')

        long_name = ('a' * 300) + '.csv'
        upload_long = SimpleUploadedFile(f'/tmp/{long_name}', csv_bytes, content_type='text/csv')
        resp_long = self.client.post('/api/v1/leads/import_csv/', {'file': upload_long}, format='multipart')
        self.assertEqual(resp_long.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(len(resp_long.data['filename']), 255)
        job_long = LeadImportJob.objects.get(id=resp_long.data['job_id'])
        self.assertEqual(len(job_long.filename), 255)
        self.assertTrue(mock_delay.called)


class GeminiExtractionIsolationTests(__import__('django.test', fromlist=['SimpleTestCase']).SimpleTestCase):
    @override_settings(GEMINI_MODEL='test-model')
    def test_concurrent_extraction(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from leads.tasks import _extract_leads_with_gemini
        import json
        barrier = Barrier(2)

        def post(url, **kwargs):
            barrier.wait(timeout=5)
            key = kwargs['headers']['x-goog-api-key']
            self.assertEqual(kwargs['timeout'], (5, 60))
            response = Mock(status_code=200)
            response.json.return_value = {'candidates': [{'content': {'parts': [{'text': json.dumps([{'email': key + '@example.test'}])}]}}]}
            return response

        def extract(key):
            org = SimpleNamespace(gemini_api_key=key, enable_ai_personalization=True)
            return _extract_leads_with_gemini('<p>Acme</p>', 'Acme', org)

        with patch('campaigns.gemini.requests.post', side_effect=post):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(extract, ['key-a', 'key-b']))
        self.assertEqual(results, [[{'email': 'key-a@example.test'}], [{'email': 'key-b@example.test'}]])


class EmailDomainErrorTests(__import__('django.test', fromlist=['SimpleTestCase']).SimpleTestCase):
    def test_invalid_inputs_return_error_for_empty_and_non_empty_blocklists(self):
        from leads.domain_blocking import email_domain_error

        invalid_inputs = (None, '', 'invalid-email', 12345, ['a@b.com'], 'user@')
        for blocked in ({'blocked.com'}, set()):
            for value in invalid_inputs:
                with self.subTest(blocked=blocked, value=value):
                    self.assertEqual(
                        email_domain_error(value, blocked),
                        'Invalid email format',
                    )

    def test_valid_inputs_preserve_blocklist_and_subdomain_matching(self):
        from leads.domain_blocking import email_domain_error

        self.assertIsNone(email_domain_error('user@allowed.com', set()))
        self.assertIsNone(email_domain_error('user@allowed.com', {'other.com'}))
        self.assertEqual(email_domain_error('user@blocked.com', {'blocked.com'}), 'Blocked domain')
        self.assertEqual(email_domain_error('user@sub.blocked.com', {'blocked.com'}), 'Blocked domain')
