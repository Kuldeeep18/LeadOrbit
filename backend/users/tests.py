import socket
from unittest.mock import patch

from django.core import mail
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from rest_framework import status
from rest_framework.test import APITestCase

from tenants.models import Organization
from users.models import User
from users.serializers import RegisterSerializer


def assert_safe_mail_warning(case, logs, email, error):
    for record, message in zip(logs.records, logs.output):
        case.assertIsNone(record.exc_info)
        case.assertIsNone(record.exc_text)
        for value in (email, str(error)):
            case.assertNotIn(value, message)
            case.assertNotIn(value, repr(record.args))
    case.assertTrue(any(
        record.levelname == 'WARNING' and type(error).__name__ in record.getMessage()
        for record in logs.records
    ))


class RegisterViewTests(APITestCase):
    @patch('users.views.send_mail')
    def test_registration_mail_failure_sanitizes_logs(self, send_mail):
        email = 'register-private@example.test'
        error = RuntimeError('private-registration-smtp')
        send_mail.side_effect = error
        with self.assertLogs('users.views', level='WARNING') as logs:
            response = self.client.post('/api/v1/auth/register/', {
                'email': email,
                'password': 'StrongPass123!',
                'organization_name': 'Registration Org',
            }, format='json')
        send_mail.assert_called_once()
        self.assertEqual(response.status_code, 201)
        self.assertIs(response.data['verification_email_sent'], False)
        self.assertNotIn(str(error), response.content.decode())
        assert_safe_mail_warning(self, logs, email, error)

    def test_register_trims_and_lowercases_email_and_trims_organization_name(self):
        response = self.client.post(
            '/api/v1/auth/register/',
            {
                'email': '  New.User@Example.COM  ',
                'password': 'StrongPass123!',
                'organization_name': '  Example Organization  ',
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        user = User.objects.get()
        organization = Organization.objects.get()
        self.assertEqual(user.email, 'new.user@example.com')
        self.assertEqual(organization.name, 'Example Organization')

    def test_register_rejects_whitespace_only_organization_name(self):
        response = self.client.post(
            '/api/v1/auth/register/',
            {
                'email': 'new@example.com',
                'password': 'StrongPass123!',
                'organization_name': '   \t  ',
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('organization_name', response.data)
        self.assertFalse(User.objects.filter(email='new@example.com').exists())
        self.assertFalse(Organization.objects.exists())

    def test_register_does_not_accept_unused_user_name_fields(self):
        response = self.client.post(
            '/api/v1/auth/register/',
            {
                'email': 'new@example.com',
                'password': 'StrongPass123!',
                'organization_name': 'Example Organization',
                'first_name': 'Ignored',
                'last_name': 'Fields',
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertNotIn('first_name', RegisterSerializer().fields)
        self.assertNotIn('last_name', RegisterSerializer().fields)

    def test_register_rejects_duplicate_email_case_insensitive(self):
        organization = Organization.objects.create(name='Existing Org')
        User.objects.create_user(
            email='Admin@Example.com',
            password='StrongPass123!',
            organization=organization,
            role=User.ROLE_ADMIN,
        )

        response = self.client.post(
            '/api/v1/auth/register/',
            {
                'email': 'admin@example.com',
                'password': 'StrongPass123!',
                'organization_name': 'New Org',
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('email', response.data)


class AuthMeViewTests(APITestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name='Org Before')
        self.user = User.objects.create_user(
            email='admin@example.com',
            password='StrongPass123!',
            organization=self.organization,
            role=User.ROLE_ADMIN,
        )
        self.client.force_authenticate(self.user)

    def test_patch_me_rejects_non_object_payloads(self):
        user = User.objects.filter(pk=self.user.pk).values()
        org = Organization.objects.filter(pk=self.organization.pk).values()
        before = user.get(), org.get()
        for body in (b'[]', b'[1]', b'""', b'"invalid"', b'0', b'7', b'1.5', b'true', b'false', b'null'):
            with self.subTest(body=body):
                response = self.client.patch('/api/v1/auth/me/', body, content_type='application/json')
                self.assertEqual((user.get(), org.get()), before)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {'detail': 'Request body must be a JSON object.'})

    def test_patch_me_rejects_non_string_passwords_without_saving(self):
        before_hash = self.user.password
        for field, value in (
            ('new_password', 12345678),
            ('new_password', True),
            ('new_password', ['EvenStronger123!']),
            ('current_password', 12345678),
            ('current_password', {'password': 'StrongPass123!'}),
            ('new_password', None),
            ('current_password', None),
        ):
            with self.subTest(field=field, value=value):
                payload = {
                    'organization_name': 'Should Not Stick',
                    'current_password': 'StrongPass123!',
                    'new_password': 'EvenStronger123!',
                    field: value,
                }
                response = self.client.patch('/api/v1/auth/me/', payload, format='json')
                self.user.refresh_from_db()
                self.organization.refresh_from_db()
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(self.user.password, before_hash)
                self.assertNotEqual(self.organization.name, 'Should Not Stick')

    def test_me_get_and_supported_patch_formats(self):
        url = '/api/v1/auth/me/'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['email'], self.user.email)
        self.assertEqual(response.data['organization']['name'], self.organization.name)
        for name, options in (
            ('Json', {'data': {'organization_name': 'Json'}, 'format': 'json'}),
            ('Form', {'data': 'organization_name=Form', 'content_type': 'application/x-www-form-urlencoded'}),
            ('Multipart', {'data': {'organization_name': 'Multipart'}, 'format': 'multipart'}),
        ):
            with self.subTest(name=name):
                response = self.client.patch(url, **options)
                self.assertEqual(response.status_code, 200)
                self.organization.refresh_from_db()
                self.assertEqual(self.organization.name, name)
        empty = self.client.patch(url, {}, format='json')
        self.assertEqual(empty.status_code, 400)
        self.assertEqual(empty.json(), {'detail': 'No changes submitted.'})

    def test_invalid_patch_preserves_permission_checks(self):
        self.user.is_email_verified = False
        for caller, expected in ((None, 401), (self.user, 403)):
            with self.subTest(expected=expected):
                self.client.force_authenticate(caller)
                response = self.client.patch('/api/v1/auth/me/', b'[1]', content_type='application/json')
                self.assertEqual(response.status_code, expected)

    def test_patch_me_updates_password_and_organization(self):
        response = self.client.patch(
            '/api/v1/auth/me/',
            {
                'organization_name': 'Org After',
                'current_password': 'StrongPass123!',
                'new_password': 'EvenStronger123!',
            },
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.organization.refresh_from_db()
        self.user.refresh_from_db()
        self.assertEqual(self.organization.name, 'Org After')
        self.assertTrue(self.user.check_password('EvenStronger123!'))

    def test_patch_me_rejects_empty_payload(self):
        response = self.client.patch('/api/v1/auth/me/', {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_delete_organization_removes_current_organization(self):
        response = self.client.delete('/api/v1/auth/delete-organization/')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(Organization.objects.filter(id=self.organization.id).exists())
        self.assertFalse(User.objects.filter(id=self.user.id).exists())

    def test_member_can_update_own_password(self):
        self.user.role = User.ROLE_MEMBER
        self.user.save(update_fields=['role'])

        response = self.client.patch(
            '/api/v1/auth/me/',
            {'current_password': 'StrongPass123!', 'new_password': 'MemberStrong123!'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('MemberStrong123!'))

    def test_member_cannot_update_organization_settings(self):
        self.user.role = User.ROLE_MEMBER
        self.user.save(update_fields=['role'])

        response = self.client.patch(
            '/api/v1/auth/me/',
            {'organization_name': 'Member Rename Attempt'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.organization.refresh_from_db()
        self.assertEqual(self.organization.name, 'Org Before')

    def test_member_cannot_delete_organization(self):
        self.user.role = User.ROLE_MEMBER
        self.user.save(update_fields=['role'])

        response = self.client.delete('/api/v1/auth/delete-organization/')

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Organization.objects.filter(id=self.organization.id).exists())
        self.assertTrue(User.objects.filter(id=self.user.id).exists())

    def test_unverified_admin_cannot_delete_organization(self):
        self.user.is_email_verified = False
        self.user.save(update_fields=['is_email_verified'])

        response = self.client.delete('/api/v1/auth/delete-organization/')

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn('verify your email', str(response.data['detail']).lower())
        self.assertTrue(Organization.objects.filter(id=self.organization.id).exists())
        self.assertTrue(User.objects.filter(id=self.user.id).exists())

    def test_patch_me_accepts_boolean_ai_personalization(self):
        for value in (False, True):
            response = self.client.patch(
                '/api/v1/auth/me/',
                {'enable_ai_personalization': value},
                format='json',
            )

            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.organization.refresh_from_db()
            self.assertEqual(self.organization.enable_ai_personalization, value)

    def test_patch_me_rejects_non_boolean_ai_personalization_without_saving(self):
        for value in ('false', 'true', 0, 1, [], {}):
            with self.subTest(value=value):
                response = self.client.patch(
                    '/api/v1/auth/me/',
                    {
                        'organization_name': 'Should Not Stick',
                        'enable_ai_personalization': value,
                    },
                    format='json',
                )

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn('enable_ai_personalization', response.data)
                self.organization.refresh_from_db()
                self.assertEqual(self.organization.name, 'Org Before')
                self.assertTrue(self.organization.enable_ai_personalization)

    def test_password_change_requires_current_password_and_changes_nothing_without_it(self):
        for current_password in (None, 'WrongPass123!'):
            payload = {'organization_name': 'Should Not Stick', 'new_password': 'EvenStronger123!'}
            if current_password:
                payload['current_password'] = current_password

            response = self.client.patch('/api/v1/auth/me/', payload, format='json')

            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn('current_password', response.data)
            self.user.refresh_from_db()
            self.organization.refresh_from_db()
            self.assertTrue(self.user.check_password('StrongPass123!'))
            self.assertEqual(self.organization.name, 'Org Before')

    def test_me_reports_whether_a_gemini_key_is_saved_without_revealing_it(self):
        self.organization.gemini_api_key = 'AIza-secret-key'
        self.organization.save(update_fields=['gemini_api_key'])

        response = self.client.get('/api/v1/auth/me/')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data['organization']['has_gemini_api_key'])
        self.assertNotIn('gemini_api_key', response.data['organization'])
        self.assertNotIn('AIza-secret-key', response.content.decode('utf-8'))

    def test_admin_can_remove_saved_gemini_key_with_empty_string(self):
        self.organization.gemini_api_key = 'AIza-secret-key'
        self.organization.save(update_fields=['gemini_api_key'])

        response = self.client.patch('/api/v1/auth/me/', {'gemini_api_key': ''}, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data['organization']['has_gemini_api_key'])
        self.organization.refresh_from_db()
        self.assertIsNone(self.organization.gemini_api_key)

    def test_patch_me_without_gemini_key_leaves_saved_key_untouched(self):
        self.organization.gemini_api_key = 'AIza-secret-key'
        self.organization.save(update_fields=['gemini_api_key'])

        response = self.client.patch(
            '/api/v1/auth/me/',
            {'organization_name': 'Org After'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.organization.refresh_from_db()
        self.assertEqual(self.organization.gemini_api_key, 'AIza-secret-key')
        self.assertTrue(response.data['organization']['has_gemini_api_key'])


class RegistrationAndLoginTests(APITestCase):
    def test_register_rejects_weak_password_without_creating_an_organization(self):
        response = self.client.post(
            '/api/v1/auth/register/',
            {'email': 'new@example.com', 'password': '12345678', 'organization_name': 'Weak Org'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('password', response.data)
        self.assertFalse(Organization.objects.filter(name='Weak Org').exists())
        self.assertFalse(User.objects.filter(email='new@example.com').exists())

    def test_login_accepts_email_in_any_case(self):
        organization = Organization.objects.create(name='Case Org')
        User.objects.create_user(
            email='Founder@Example.com',
            password='StrongPass123!',
            organization=organization,
            role=User.ROLE_ADMIN,
        )

        response = self.client.post(
            '/api/v1/token/',
            {'email': 'founder@example.com', 'password': 'StrongPass123!'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('access', response.data)

    def test_login_still_rejects_wrong_password(self):
        organization = Organization.objects.create(name='Case Org')
        User.objects.create_user(
            email='founder@example.com',
            password='StrongPass123!',
            organization=organization,
            role=User.ROLE_ADMIN,
        )

        response = self.client.post(
            '/api/v1/token/',
            {'email': 'FOUNDER@example.com', 'password': 'WrongPass123!'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


@override_settings(AUTH_RATE_LIMIT_PER_MINUTE=0)
class EmailVerificationFlowTests(APITestCase):
    def test_full_email_verification_flow(self):
        with override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'):
            reg_res = self.client.post(
                '/api/v1/auth/register/',
                {
                    'email': 'verifyme@example.com',
                    'password': 'StrongPassword123!',
                    'organization_name': 'Verify Org',
                },
                format='json',
            )
        self.assertEqual(reg_res.status_code, 201)
        self.assertFalse(reg_res.data['user']['is_email_verified'])
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('token=', mail.outbox[0].body)

        token = mail.outbox[0].body.split('token=')[1].strip()
        access_token = reg_res.data['access']

        # Unverified user is blocked from protected API endpoints
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access_token}')
        blocked_res = self.client.get('/api/v1/leads/')
        self.assertEqual(blocked_res.status_code, 403)

        # Verify email with signed token
        verify_res = self.client.get(f'/api/v1/auth/verify-email/{token}/')
        self.assertEqual(verify_res.status_code, 200)
        self.assertTrue(verify_res.data['is_email_verified'])

        user = User.objects.get(email='verifyme@example.com')
        self.assertTrue(user.is_email_verified)

        # Verified user can now access protected API endpoints
        allowed_res = self.client.get('/api/v1/leads/')
        self.assertEqual(allowed_res.status_code, 200)

    def test_invalid_verification_token_returns_400(self):
        res = self.client.get('/api/v1/auth/verify-email/invalid-token/')
        self.assertEqual(res.status_code, 400)

    @patch(
        'campaigns.tasks.socket.getaddrinfo',
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))],
    )
    def test_admin_can_update_and_clear_webhook_settings_without_exposing_secret(self, _getaddrinfo):
        org = Organization.objects.create(name='Webhook Org')
        admin = User.objects.create_user(
            email='webhook-admin@example.com',
            password='Password123!',
            organization=org,
            role='ADMIN',
            is_email_verified=True,
        )
        self.client.force_authenticate(user=admin)

        res = self.client.patch(
            '/api/v1/auth/me/',
            {
                'webhook_url': 'https://hooks.example.com/leadorbit',
                'webhook_secret': 'super-secret-value',
            },
            format='json',
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['organization']['webhook_url'], 'https://hooks.example.com/leadorbit')
        self.assertTrue(res.data['organization']['has_webhook_secret'])
        self.assertNotIn('webhook_secret', res.data['organization'])

        # Omitting webhook_secret preserves the existing secret.
        res_omit = self.client.patch(
            '/api/v1/auth/me/',
            {'organization_name': 'Webhook Org Renamed'},
            format='json',
        )
        self.assertEqual(res_omit.status_code, 200)
        org.refresh_from_db()
        self.assertEqual(org.webhook_secret, 'super-secret-value')
        self.assertTrue(res_omit.data['organization']['has_webhook_secret'])

        # Empty string clears webhook_secret.
        res_clear = self.client.patch(
            '/api/v1/auth/me/',
            {'webhook_secret': ''},
            format='json',
        )
        self.assertEqual(res_clear.status_code, 200)
        org.refresh_from_db()
        self.assertEqual(org.webhook_secret, '')
        self.assertFalse(res_clear.data['organization']['has_webhook_secret'])

    def test_member_cannot_update_webhook_settings(self):
        org = Organization.objects.create(name='Member Webhook Org')
        member = User.objects.create_user(
            email='webhook-member@example.com',
            password='Password123!',
            organization=org,
            role='MEMBER',
            is_email_verified=True,
        )
        self.client.force_authenticate(user=member)

        res = self.client.patch(
            '/api/v1/auth/me/',
            {'webhook_url': 'https://hooks.example.com/leadorbit'},
            format='json',
        )
        self.assertEqual(res.status_code, 403)

    @patch(
        'campaigns.tasks.socket.getaddrinfo',
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 80))],
    )
    def test_patch_me_rejects_unsafe_webhook_url(self, _getaddrinfo):
        org = Organization.objects.create(name='Unsafe Webhook Org')
        admin = User.objects.create_user(
            email='unsafe-admin@example.com',
            password='Password123!',
            organization=org,
            role='ADMIN',
            is_email_verified=True,
        )
        self.client.force_authenticate(user=admin)

        res = self.client.patch(
            '/api/v1/auth/me/',
            {'webhook_url': 'http://internal.example.com/hook'},
            format='json',
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn('webhook_url', res.data)
        org.refresh_from_db()
        self.assertEqual(org.webhook_url, '')

    def test_admin_can_clear_webhook_url_with_empty_string(self):
        org = Organization.objects.create(
            name='Clear URL Org',
            webhook_url='https://hooks.example.com/leadorbit',
        )
        admin = User.objects.create_user(
            email='clear-url-admin@example.com',
            password='Password123!',
            organization=org,
            role='ADMIN',
            is_email_verified=True,
        )
        self.client.force_authenticate(user=admin)

        res = self.client.patch(
            '/api/v1/auth/me/',
            {'webhook_url': ''},
            format='json',
        )
        self.assertEqual(res.status_code, 200)
        org.refresh_from_db()
        self.assertEqual(org.webhook_url, '')
        self.assertEqual(res.data['organization']['webhook_url'], '')

    @patch('users.views.verify_cname_record', return_value='track.leadorbit.example.com')
    def test_admin_can_set_verify_and_clear_custom_tracking_domain(self, _verify):
        org = Organization.objects.create(name='Custom Domain Org')
        admin = User.objects.create_user(
            email='cd-admin@example.com',
            password='Password123!',
            organization=org,
            role='ADMIN',
            is_email_verified=True,
        )
        self.client.force_authenticate(user=admin)

        res = self.client.patch(
            '/api/v1/auth/me/',
            {'custom_tracking_domain': 'Track.Company.COM.'},
            format='json',
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['organization']['custom_tracking_domain'], 'track.company.com')
        self.assertFalse(res.data['organization']['custom_tracking_domain_verified'])

        verify_res = self.client.post('/api/v1/auth/verify-tracking-domain/', format='json')
        self.assertEqual(verify_res.status_code, 200)
        self.assertTrue(verify_res.data['custom_tracking_domain_verified'])
        self.assertIsNotNone(verify_res.data['custom_tracking_domain_verified_at'])

        clear_res = self.client.patch(
            '/api/v1/auth/me/',
            {'custom_tracking_domain': ''},
            format='json',
        )
        self.assertEqual(clear_res.status_code, 200)
        self.assertIsNone(clear_res.data['organization']['custom_tracking_domain'])
        self.assertFalse(clear_res.data['organization']['custom_tracking_domain_verified'])

    def test_member_cannot_set_or_verify_custom_tracking_domain(self):
        org = Organization.objects.create(name='Member CD Org')
        member = User.objects.create_user(
            email='cd-member@example.com',
            password='Password123!',
            organization=org,
            role='MEMBER',
            is_email_verified=True,
        )
        self.client.force_authenticate(user=member)

        res = self.client.patch(
            '/api/v1/auth/me/',
            {'custom_tracking_domain': 'track.member.example.com'},
            format='json',
        )
        self.assertEqual(res.status_code, 403)

        verify_res = self.client.post('/api/v1/auth/verify-tracking-domain/', format='json')
        self.assertEqual(verify_res.status_code, 403)

    @patch(
        'users.views.verify_cname_record',
        side_effect=Exception('should not be called') if False else None,
    )
    def test_failed_verification_resets_stale_verified_status(self, verify_mock):
        from tenants.custom_domain import CustomDomainValidationError

        verify_mock.side_effect = CustomDomainValidationError('No CNAME record found.')
        org = Organization.objects.create(
            name='Stale CD Org',
            custom_tracking_domain='track.stale.example.com',
            custom_tracking_domain_verified=True,
        )
        admin = User.objects.create_user(
            email='stale-admin@example.com',
            password='Password123!',
            organization=org,
            role='ADMIN',
            is_email_verified=True,
        )
        self.client.force_authenticate(user=admin)

        res = self.client.post('/api/v1/auth/verify-tracking-domain/', format='json')
        self.assertEqual(res.status_code, 400)
        org.refresh_from_db()
        self.assertFalse(org.custom_tracking_domain_verified)
        self.assertIsNone(org.custom_tracking_domain_verified_at)

    @patch('users.views.verify_cname_record')
    def test_concurrent_domain_change_during_verification_returns_409(self, verify_mock):
        org = Organization.objects.create(
            name='Race CD Org',
            custom_tracking_domain='track.first.example.com',
            custom_tracking_domain_verified=False,
        )
        admin = User.objects.create_user(
            email='race-admin@example.com',
            password='Password123!',
            organization=org,
            role='ADMIN',
            is_email_verified=True,
        )
        self.client.force_authenticate(user=admin)

        def change_domain_mid_verification(_domain):
            Organization.objects.filter(pk=org.pk).update(
                custom_tracking_domain='track.second.example.com',
                custom_tracking_domain_verified=False,
            )
            return 'track.leadorbit.example.com'

        verify_mock.side_effect = change_domain_mid_verification
        res = self.client.post('/api/v1/auth/verify-tracking-domain/', format='json')
        self.assertEqual(res.status_code, 409)
        org.refresh_from_db()
        self.assertEqual(org.custom_tracking_domain, 'track.second.example.com')
        self.assertFalse(org.custom_tracking_domain_verified)


@override_settings(AUTH_RATE_LIMIT_PER_MINUTE=0)
class ResendVerificationTests(APITestCase):
    ENDPOINT = '/api/v1/auth/resend-verification/'
    GENERIC_RESPONSE = {
        'detail': 'If an unverified account exists for this email, a verification link has been sent.',
    }

    def test_resend_verification_missing_email_returns_400(self):
        response = self.client.post(self.ENDPOINT, {}, format='json')

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data, {'detail': 'Email is required.'})

    def test_resend_verification_unknown_email_returns_generic_response(self):
        with override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'):
            response = self.client.post(
                self.ENDPOINT,
                {'email': 'unknown@example.com'},
                format='json',
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, self.GENERIC_RESPONSE)
        self.assertEqual(len(mail.outbox), 0)

    def test_resend_verification_verified_user_returns_generic_response_without_sending(self):
        org = Organization.objects.create(name='Verified Org')
        User.objects.create_user(
            email='verified@example.com',
            password='StrongPass123!',
            organization=org,
            role=User.ROLE_ADMIN,
            is_email_verified=True,
        )

        with override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'):
            response = self.client.post(
                self.ENDPOINT,
                {'email': 'verified@example.com'},
                format='json',
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, self.GENERIC_RESPONSE)
        self.assertEqual(len(mail.outbox), 0)

    def test_resend_verification_unverified_user_sends_email(self):
        org = Organization.objects.create(name='Unverified Org')
        User.objects.create_user(
            email='unverified@example.com',
            password='StrongPass123!',
            organization=org,
            role=User.ROLE_ADMIN,
            is_email_verified=False,
        )

        with override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'):
            response = self.client.post(
                self.ENDPOINT,
                {'email': 'unverified@example.com'},
                format='json',
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, self.GENERIC_RESPONSE)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('token=', mail.outbox[0].body)

    @patch('users.views.send_mail')
    def test_resend_verification_email_failure_logs_warning_and_returns_generic_response(
        self, mock_send_mail
    ):
        org = Organization.objects.create(name='SMTP Failure Org')
        User.objects.create_user(
            email='failing@example.com',
            password='StrongPass123!',
            organization=org,
            role=User.ROLE_ADMIN,
            is_email_verified=False,
        )
        mock_send_mail.side_effect = RuntimeError('Sensitive SMTP server error')

        with self.assertLogs('users.views', level='WARNING') as captured_logs:
            response = self.client.post(
                self.ENDPOINT,
                {'email': 'failing@example.com'},
                format='json',
            )

        mock_send_mail.assert_called_once()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, self.GENERIC_RESPONSE)
        self.assertNotIn('Sensitive SMTP server error', response.content.decode('utf-8'))
        assert_safe_mail_warning(self, captured_logs, 'failing@example.com', mock_send_mail.side_effect)


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    FRONTEND_BASE_URL='https://frontend.example.test',
    AUTH_RATE_LIMIT_PER_MINUTE=0,
)
class OrganizationTeamTests(APITestCase):
    TEAM_URL = '/api/v1/auth/team-members/'
    ACCEPT_URL = '/api/v1/auth/accept-invite/'
    PASSWORD = 'UnusualPass!721'

    @classmethod
    def setUpTestData(cls):
        cls.org = Organization.objects.create(name='Team One')
        cls.other_org = Organization.objects.create(name='Team Two')
        cls.admin = User.objects.create_user(
            email='owner@team-one.test', password=cls.PASSWORD,
            organization=cls.org, role=User.ROLE_ADMIN,
        )
        cls.manager = User.objects.create_user(
            email='manager@team-one.test', password=cls.PASSWORD,
            organization=cls.org, role=User.ROLE_MANAGER,
        )
        cls.member = User.objects.create_user(
            email='member@team-one.test', password=cls.PASSWORD,
            organization=cls.org, role=User.ROLE_MEMBER,
        )
        cls.foreign_admin = User.objects.create_user(
            email='owner@team-two.test', password=cls.PASSWORD,
            organization=cls.other_org, role=User.ROLE_ADMIN,
        )

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.addCleanup(cache.clear)
        self.client.force_authenticate(self.admin)

    def member_url(self, member):
        return f'{self.TEAM_URL}{member.pk}/'

    def invite(self, email='new@team-one.test', role=User.ROLE_MEMBER, **extra):
        return self.client.post(
            self.TEAM_URL + 'invite/',
            {'email': email, 'role': role, **extra}, format='json',
        )

    def invite_token(self):
        from urllib.parse import parse_qs, urlsplit

        link = next(line for line in mail.outbox[-1].body.splitlines() if line.startswith('https://'))
        parsed = urlsplit(link)
        self.assertEqual(parsed.netloc, 'frontend.example.test')
        self.assertEqual(parsed.path, '/accept-invite.html')
        self.assertEqual(parsed.query, '')
        return parse_qs(parsed.fragment)['token'][0]

    def accept(self, token, password=None, **extra):
        self.client.force_authenticate(user=None)
        return self.client.post(
            self.ACCEPT_URL,
            {'token': token, 'password': self.PASSWORD if password is None else password, **extra},
            format='json',
        )

    def test_list_only_returns_own_members_and_safe_fields(self):
        self.member.role = User.ROLE_LEGACY_USER
        self.member.is_active = False
        self.member.save(update_fields=['role', 'is_active'])
        response = self.client.get(self.TEAM_URL, {'organization_id': str(self.other_org.pk)})
        self.assertEqual(response.status_code, 200)
        members = {row['email']: row for row in response.data}
        self.assertEqual(set(members), {self.admin.email, self.manager.email, self.member.email})
        self.assertEqual(members[self.member.email]['role'], User.ROLE_MEMBER)
        self.assertFalse(members[self.member.email]['is_active'])
        self.assertEqual(
            set(members[self.admin.email]),
            {'id', 'email', 'role', 'is_active', 'is_email_verified', 'created_at'},
        )

    def test_all_management_endpoints_reject_unauthenticated_and_non_admin_users(self):
        unverified = User.objects.create_user(
            email='unverified@team-one.test', organization=self.org,
            role=User.ROLE_ADMIN, is_email_verified=False,
        )
        inactive = User.objects.create_user(
            email='inactive@team-one.test', organization=self.org,
            role=User.ROLE_ADMIN, is_active=False,
        )
        for user, expected in (
            (None, 401), (self.manager, 403), (self.member, 403),
            (unverified, 403), (inactive, 403),
        ):
            with self.subTest(user=user):
                self.client.force_authenticate(user)
                for response in (
                    self.client.get(self.TEAM_URL),
                    self.invite(),
                    self.client.patch(self.member_url(self.member), {'role': 'ADMIN'}, format='json'),
                    self.client.post(self.member_url(self.member) + 'deactivate/'),
                ):
                    self.assertEqual(response.status_code, expected)

    def test_cross_tenant_changes_return_not_found(self):
        role_response = self.client.patch(
            self.member_url(self.foreign_admin), {'role': 'MEMBER'}, format='json',
        )
        deactivate_response = self.client.post(self.member_url(self.foreign_admin) + 'deactivate/')
        self.assertEqual(role_response.status_code, 404)
        self.assertEqual(deactivate_response.status_code, 404)
        self.foreign_admin.refresh_from_db()
        self.assertEqual(self.foreign_admin.role, User.ROLE_ADMIN)
        self.assertTrue(self.foreign_admin.is_active)

    def test_valid_role_change_and_deactivation(self):
        response = self.client.patch(
            self.member_url(self.member),
            {'role': 'MANAGER', 'organization': str(self.other_org.pk), 'is_staff': True},
            format='json',
        )
        self.assertEqual(response.status_code, 200)
        self.member.refresh_from_db()
        self.assertEqual(self.member.role, User.ROLE_MANAGER)
        self.assertEqual(self.member.organization_id, self.org.pk)
        self.assertFalse(self.member.is_staff)
        response = self.client.post(self.member_url(self.member) + 'deactivate/')
        self.assertEqual(response.status_code, 200)
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_active)
        self.assertEqual(self.member.role, User.ROLE_MANAGER)

    def test_invalid_role_and_inactive_role_changes_rejected(self):
        for role in ('OWNER', 'USER', ''):
            with self.subTest(role=role):
                response = self.client.patch(self.member_url(self.member), {'role': role}, format='json')
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.invite(role=role).status_code, 400)
        self.client.post(self.member_url(self.member) + 'deactivate/')
        response = self.client.patch(self.member_url(self.member), {'role': 'ADMIN'}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_cannot_demote_or_deactivate_last_usable_admin(self):
        User.objects.create_user(
            email='inactive-admin@team-one.test', organization=self.org,
            role=User.ROLE_ADMIN, is_active=False,
        )
        User.objects.create_user(
            email='unverified-admin@team-one.test', organization=self.org,
            role=User.ROLE_ADMIN, is_email_verified=False,
        )
        response = self.client.patch(self.member_url(self.admin), {'role': 'MANAGER'}, format='json')
        self.assertEqual(response.status_code, 400)
        response = self.client.post(self.member_url(self.admin) + 'deactivate/')
        self.assertEqual(response.status_code, 400)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)
        self.assertEqual(self.admin.role, User.ROLE_ADMIN)

    def test_self_demotion_allowed_only_when_another_usable_admin_remains(self):
        self.assertEqual(
            self.client.patch(self.member_url(self.manager), {'role': 'ADMIN'}, format='json').status_code,
            200,
        )
        self.assertEqual(
            self.client.patch(self.member_url(self.admin), {'role': 'MEMBER'}, format='json').status_code,
            200,
        )
        # Even a stale authenticated user object cannot mutate team access.
        self.assertEqual(self.invite().status_code, 403)
        self.manager.refresh_from_db()
        self.client.force_authenticate(self.manager)
        self.assertEqual(
            self.client.post(self.member_url(self.manager) + 'deactivate/').status_code,
            400,
        )

    def test_deactivation_rejects_login_access_and_refresh_tokens(self):
        from rest_framework_simplejwt.tokens import RefreshToken
        from rest_framework.test import APIClient

        refresh = RefreshToken.for_user(self.member)
        self.assertEqual(self.client.post(self.member_url(self.member) + 'deactivate/').status_code, 200)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {refresh.access_token}')
        self.assertEqual(client.get('/api/v1/auth/me/').status_code, 401)
        client.credentials()
        self.assertEqual(client.post('/api/v1/token/refresh/', {'refresh': str(refresh)}, format='json').status_code, 401)
        self.assertEqual(client.post(
            '/api/v1/token/', {'email': self.member.email, 'password': self.PASSWORD}, format='json',
        ).status_code, 401)

    def test_invitation_acceptance_binds_email_org_and_role_and_cannot_replay(self):
        from users.models import OrganizationInvite

        response = self.invite('New@Team-One.test', User.ROLE_MANAGER, organization_id=str(self.other_org.pk))
        self.assertEqual(response.status_code, 202)
        self.assertEqual(set(response.data), {'detail'})
        self.assertEqual(mail.outbox[-1].to, ['new@team-one.test'])
        token = self.invite_token()
        self.assertNotIn(token, str(response.data))
        self.assertEqual(self.accept(
            token, role='ADMIN', email='hijack@example.test', organization_id=str(self.other_org.pk),
        ).status_code, 201)
        invited = User.objects.get(email='new@team-one.test')
        self.assertEqual(invited.organization_id, self.org.pk)
        self.assertEqual(invited.role, User.ROLE_MANAGER)
        self.assertTrue(invited.is_email_verified)
        self.assertTrue(invited.check_password(self.PASSWORD))
        self.assertFalse(invited.is_staff)
        self.assertIsNotNone(OrganizationInvite.objects.get(email=invited.email).accepted_at)
        self.assertEqual(self.accept(token).status_code, 400)

    def test_existing_cross_tenant_and_own_emails_get_generic_response(self):
        from users.models import OrganizationInvite

        expected = self.invite('new@team-one.test').data
        for email in (self.foreign_admin.email.upper(), self.member.email):
            response = self.invite(email)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.data, expected)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(OrganizationInvite.objects.count(), 1)

    def test_bad_expired_and_mismatched_tokens_rejected(self):
        from datetime import timedelta
        from django.core import signing
        from django.utils import timezone
        from users.models import OrganizationInvite
        from users.team import INVITE_SALT

        self.invite()
        token = self.invite_token()
        invite = OrganizationInvite.objects.get()
        wrong_org = signing.dumps(
            {'invite_id': str(invite.pk), 'organization_id': str(self.other_org.pk)}, salt=INVITE_SALT,
        )
        for invalid in (token + 'x', wrong_org, signing.dumps({'invite_id': 'invalid'}, salt=INVITE_SALT)):
            self.assertEqual(self.accept(invalid).status_code, 400)
        invite.expires_at = timezone.now() - timedelta(seconds=1)
        invite.save(update_fields=['expires_at'])
        self.assertEqual(self.accept(token).status_code, 400)
        self.assertFalse(User.objects.filter(email=invite.email).exists())

    def test_signed_timestamp_expiry_rejected(self):
        import time
        from django.core import signing
        from users.models import OrganizationInvite
        from users.team import INVITE_MAX_AGE, INVITE_SALT

        self.invite()
        invite = OrganizationInvite.objects.get()
        with patch('django.core.signing.time.time', return_value=time.time() - INVITE_MAX_AGE - 5):
            token = signing.dumps(
                {'invite_id': str(invite.pk), 'organization_id': str(invite.organization_id)},
                salt=INVITE_SALT,
            )
        self.assertEqual(self.accept(token).status_code, 400)

    def test_password_validation_does_not_consume_invite(self):
        self.invite()
        token = self.invite_token()
        response = self.accept(token, password='123')
        self.assertEqual(response.status_code, 400)
        self.assertIn('password', response.data)
        self.assertEqual(self.accept(token).status_code, 201)

    def test_resending_revokes_old_invitation(self):
        self.invite(role='MEMBER')
        old_token = self.invite_token()
        self.invite(role='ADMIN')
        new_token = self.invite_token()
        self.assertEqual(self.accept(old_token).status_code, 400)
        self.assertEqual(self.accept(new_token).status_code, 201)
        self.assertEqual(User.objects.get(email='new@team-one.test').role, 'ADMIN')

    def test_existing_account_created_after_invite_is_not_modified(self):
        self.invite()
        token = self.invite_token()
        existing = User.objects.create_user(
            email='NEW@team-one.test', password='ExistingPassword!823', organization=self.other_org,
        )
        self.assertEqual(self.accept(token).status_code, 400)
        existing.refresh_from_db()
        self.assertEqual(existing.organization_id, self.other_org.pk)
        self.assertTrue(existing.check_password('ExistingPassword!823'))

    @patch('users.team.send_mail', side_effect=RuntimeError('SMTP failed'))
    def test_delivery_failure_invalidates_invite(self, _send_mail):
        from users.models import OrganizationInvite

        response = self.invite()
        self.assertEqual(response.status_code, 503)
        self.assertFalse(OrganizationInvite.objects.exists())



class ConcurrentTeamManagementTests(TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_concurrent_self_demotions_preserve_one_admin(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from django.db import connections
        from rest_framework.exceptions import ValidationError
        from users.team import change_member

        organization = Organization.objects.create(name='Concurrent Team')
        admins = [
            User.objects.create_user(
                email=f'admin-{idx}@concurrent.test',
                organization=organization,
                role=User.ROLE_ADMIN,
            )
            for idx in range(2)
        ]
        barrier = Barrier(2)

        def demote(admin_id):
            try:
                actor = User.objects.get(pk=admin_id)
                barrier.wait(timeout=10)
                change_member(actor, admin_id, role=User.ROLE_MEMBER)
                return 'updated'
            except ValidationError:
                return 'blocked'
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(demote, [admin.pk for admin in admins]))
        self.assertCountEqual(results, ['updated', 'blocked'])
        self.assertEqual(User.objects.filter(
            organization=organization, role=User.ROLE_ADMIN,
            is_active=True, is_email_verified=True,
        ).count(), 1)


class AccountDeactivationTests(APITestCase):
    def setUp(self):
        self.organization = Organization.objects.create(name='Test Org')
        self.user = User.objects.create_user(
            email='user@example.com',
            password='StrongPass123!',
            organization=self.organization,
            role=User.ROLE_MEMBER,
        )
        self.other_user = User.objects.create_user(
            email='other@example.com',
            password='StrongPass123!',
            organization=self.organization,
            role=User.ROLE_MEMBER,
        )

    def test_unauthenticated_request_is_rejected(self):
        response = self.client.delete(
            '/api/v1/auth/account/',
            {'email': 'user@example.com'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_authenticated_user_can_deactivate_own_account_with_correct_email(self):
        from datetime import timedelta
        from django.utils import timezone

        self.client.force_authenticate(self.user)
        before = timezone.now()
        response = self.client.delete(
            '/api/v1/auth/account/',
            {'email': 'user@example.com'},
            format='json',
        )
        after = timezone.now()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {'message': 'Account scheduled for deletion in 30 days.'})

        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertIsNotNone(self.user.deletion_scheduled_at)
        expected_scheduled_min = before + timedelta(days=30)
        expected_scheduled_max = after + timedelta(days=30)
        self.assertTrue(expected_scheduled_min <= self.user.deletion_scheduled_at <= expected_scheduled_max)

    def test_authenticated_user_can_deactivate_with_case_insensitive_email(self):
        self.client.force_authenticate(self.user)
        response = self.client.delete(
            '/api/v1/auth/account/',
            {'email': 'USER@EXAMPLE.COM'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_incorrect_confirmation_email_is_rejected(self):
        self.client.force_authenticate(self.user)
        response = self.client.delete(
            '/api/v1/auth/account/',
            {'email': 'wrong@example.com'},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('email', response.data)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertIsNone(self.user.deletion_scheduled_at)

    def test_missing_confirmation_email_is_rejected(self):
        self.client.force_authenticate(self.user)
        response = self.client.delete(
            '/api/v1/auth/account/',
            {},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('email', response.data)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertIsNone(self.user.deletion_scheduled_at)

    def test_cannot_deactivate_another_users_account(self):
        self.client.force_authenticate(self.user)
        response = self.client.delete(
            '/api/v1/auth/account/',
            {'email': self.other_user.email},
            format='json',
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.other_user.refresh_from_db()
        self.assertTrue(self.other_user.is_active)
        self.assertIsNone(self.other_user.deletion_scheduled_at)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)

    def test_user_data_is_not_immediately_hard_deleted(self):
        self.client.force_authenticate(self.user)
        user_id = self.user.id
        org_id = self.organization.id

        response = self.client.delete(
            '/api/v1/auth/account/',
            {'email': self.user.email},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertTrue(User.objects.filter(id=user_id).exists())
        self.assertTrue(Organization.objects.filter(id=org_id).exists())

    def test_repeated_deactivation_requests_do_not_reset_original_schedule(self):
        from datetime import timedelta
        from django.utils import timezone

        fixed_schedule = timezone.now() + timedelta(days=20)
        self.user.is_active = False
        self.user.deletion_scheduled_at = fixed_schedule
        self.user.save(update_fields=['is_active', 'deletion_scheduled_at'])

        self.client.force_authenticate(self.user)
        response = self.client.delete(
            '/api/v1/auth/account/',
            {'email': self.user.email},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.user.refresh_from_db()
        self.assertEqual(self.user.deletion_scheduled_at, fixed_schedule)

    def test_deactivated_user_cannot_obtain_token(self):
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])

        response = self.client.post(
            '/api/v1/token/',
            {'email': self.user.email, 'password': 'StrongPass123!'},
            format='json',
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_deactivated_user_cannot_access_protected_endpoints_with_existing_token(self):
        token_response = self.client.post(
            '/api/v1/token/',
            {'email': self.user.email, 'password': 'StrongPass123!'},
            format='json',
        )
        access_token = token_response.data['access']

        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access_token}')
        res_before = self.client.get('/api/v1/auth/me/')
        self.assertEqual(res_before.status_code, status.HTTP_200_OK)

        deact_res = self.client.delete(
            '/api/v1/auth/account/',
            {'email': self.user.email},
            format='json',
        )
        self.assertEqual(deact_res.status_code, status.HTTP_200_OK)

        res_after = self.client.get('/api/v1/auth/me/')
        self.assertEqual(res_after.status_code, status.HTTP_401_UNAUTHORIZED)

    def _promote_user_to_admin(self):
        self.user.role = User.ROLE_ADMIN
        self.user.is_email_verified = True
        self.user.save(update_fields=['role', 'is_email_verified'])

    def _deactivate_user(self):
        self.client.force_authenticate(self.user)
        return self.client.delete(
            '/api/v1/auth/account/', {'email': self.user.email}, format='json'
        )

    def test_last_active_verified_admin_cannot_deactivate_with_active_members(self):
        self._promote_user_to_admin()
        User.objects.create_user(
            email='unverified-admin@example.com', organization=self.organization,
            role=User.ROLE_ADMIN, is_email_verified=False,
        )
        User.objects.create_user(
            email='inactive-admin@example.com', organization=self.organization,
            role=User.ROLE_ADMIN, is_email_verified=True, is_active=False,
        )
        response = self._deactivate_user()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('last active admin', response.data['detail'])
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.assertIsNone(self.user.deletion_scheduled_at)

    def test_admin_can_deactivate_when_another_active_verified_admin_remains(self):
        self._promote_user_to_admin()
        self.other_user.role = User.ROLE_ADMIN
        self.other_user.is_email_verified = True
        self.other_user.save(update_fields=['role', 'is_email_verified'])
        response = self._deactivate_user()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_solo_admin_can_deactivate(self):
        self._promote_user_to_admin()
        self.other_user.delete()
        response = self._deactivate_user()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_last_admin_can_deactivate_when_other_members_are_inactive(self):
        self._promote_user_to_admin()
        self.other_user.is_active = False
        self.other_user.save(update_fields=['is_active'])
        response = self._deactivate_user()
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    AUTH_RATE_LIMIT_PER_MINUTE=0,
)
class EmailVerificationSecurityTests(APITestCase):
    VERIFY_URL = '/api/v1/auth/verify-email/'

    def setUp(self):
        self.org = Organization.objects.create(name='Verify Security Org')
        self.user = User.objects.create_user(
            email='verify-sec@example.com',
            password='StrongPass123!',
            organization=self.org,
            role=User.ROLE_ADMIN,
            is_email_verified=False,
        )

    @override_settings(DEBUG=False, FRONTEND_BASE_URL='')
    @patch('users.views.send_mail')
    def test_send_verification_email_rejects_blank_frontend_base_url(self, mock_send_mail):
        from users.views import send_verification_email

        with self.assertRaises(ValueError):
            send_verification_email(self.user)
        mock_send_mail.assert_not_called()

    def test_verify_email_rejects_deactivated_user(self):
        from users.views import generate_email_verification_token

        token = generate_email_verification_token(self.user)
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])

        response = self.client.get(f'{self.VERIFY_URL}?token={token}')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_email_verified)
