import socket
from unittest.mock import patch

from django.core import mail
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from tenants.models import Organization
from users.models import User


class RegisterViewTests(APITestCase):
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
        mock_send_mail.side_effect = Exception('Sensitive SMTP server error')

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
        self.assertTrue(
            any('Sensitive SMTP server error' in message for message in captured_logs.output)
        )
