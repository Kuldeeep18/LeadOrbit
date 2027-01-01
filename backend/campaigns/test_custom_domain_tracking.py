from django.test import TestCase, override_settings
from django.utils import timezone

from campaigns.models import Campaign, CampaignLead, SequenceStep
from campaigns.tasks import generate_click_token, rewrite_email_links
from leads.models import Lead
from tenants.models import Organization


class CustomDomainTrackingTests(TestCase):
    def setUp(self):
        self.verified_org = Organization.objects.create(
            name='Verified Tracking Org',
            custom_tracking_domain='track.verified.example.com',
            custom_tracking_domain_verified=True,
            custom_tracking_domain_verified_at=timezone.now(),
        )
        self.unverified_org = Organization.objects.create(
            name='Unverified Tracking Org',
            custom_tracking_domain='track.unverified.example.com',
            custom_tracking_domain_verified=False,
        )
        self.lead = Lead.objects.create(organization=self.verified_org, email='lead@example.com')
        self.campaign = Campaign.objects.create(organization=self.verified_org, name='Test Campaign')
        self.step = SequenceStep.objects.create(
            organization=self.verified_org,
            campaign=self.campaign,
            step_order=1,
            channel_type='EMAIL',
        )
        self.clead = CampaignLead.objects.create(
            organization=self.verified_org,
            campaign=self.campaign,
            lead=self.lead,
            current_step=self.step,
        )

    @override_settings(BACKEND_BASE_URL='https://api.leadorbit.example.com')
    def test_rewrite_email_links_uses_verified_custom_domain_and_falls_back(self):
        html = '<p><a href="https://dest.example.com/offer">Offer</a></p>'
        verified_html = rewrite_email_links(html, self.clead.id, self.step.id, organization=self.verified_org)
        self.assertIn('https://track.verified.example.com/api/v1/clicks/track/?', verified_html)

        unverified_html = rewrite_email_links(html, self.clead.id, self.step.id, organization=self.unverified_org)
        self.assertIn('https://api.leadorbit.example.com/api/v1/clicks/track/?', unverified_html)

    def test_click_tracking_rejects_cross_organization_custom_domain(self):
        dest = 'https://dest.example.com/offer'
        token = generate_click_token(self.clead.id, self.step.id, dest)

        other_org = Organization.objects.create(
            name='Other Verified Org',
            custom_tracking_domain='track.other.example.com',
            custom_tracking_domain_verified=True,
            custom_tracking_domain_verified_at=timezone.now(),
        )

        res = self.client.get(
            '/api/v1/clicks/track/',
            {'t': token, 'dest': dest},
            HTTP_HOST=other_org.custom_tracking_domain,
        )
        self.assertEqual(res.status_code, 400)

        ok_res = self.client.get(
            '/api/v1/clicks/track/',
            {'t': token, 'dest': dest},
            HTTP_HOST=self.verified_org.custom_tracking_domain,
        )
        self.assertEqual(ok_res.status_code, 302)
        self.assertEqual(ok_res['Location'], dest)

    def test_verified_custom_domain_blocks_non_tracking_endpoints_with_404(self):
        for path in (
            '/admin/',
            '/api/v1/token/',
            '/api/v1/auth/register/',
            '/api/v1/webhooks/email/',
            '/api/v1/campaigns/',
        ):
            with self.subTest(path=path):
                res = self.client.get(path, HTTP_HOST=self.verified_org.custom_tracking_domain)
                self.assertEqual(res.status_code, 404)

    def test_primary_host_non_tracking_endpoints_remain_accessible(self):
        res = self.client.get('/api/v1/campaigns/', HTTP_HOST='testserver')
        self.assertEqual(res.status_code, 401)  # Reaches DRF auth, not blocked with 404


@override_settings(ALLOWED_HOSTS=['api.leadorbit.com'])
class StrictAllowedHostsTrackingTests(CustomDomainTrackingTests):
    """Runs every test above with a locked-down ALLOWED_HOSTS, plus the cases below."""

    def test_primary_host_non_tracking_endpoints_remain_accessible(self):
        res = self.client.get('/api/v1/campaigns/', HTTP_HOST='api.leadorbit.com')
        self.assertEqual(res.status_code, 401)

    def test_click_and_open_aliases_work_on_verified_domain(self):
        dest = 'https://dest.example.com/offer'
        token = generate_click_token(self.clead.id, self.step.id, dest)
        res = self.client.get('/c/', {'t': token, 'dest': dest}, HTTP_HOST='track.verified.example.com')
        self.assertEqual(res.status_code, 302)
        self.assertEqual(res['Location'], dest)

        for path in ('/o/', '/api/v1/opens/track/'):
            with self.subTest(path=path):
                res = self.client.get(path, HTTP_HOST='track.verified.example.com')
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res['Content-Type'], 'image/gif')
                self.assertEqual(res.wsgi_request.custom_domain_org, self.verified_org)

    @override_settings(SECURE_SSL_REDIRECT=True)
    def test_https_redirect_works_on_verified_domain(self):
        res = self.client.get('/api/v1/opens/track/', HTTP_HOST='track.verified.example.com')
        self.assertEqual(res.status_code, 301)
        self.assertEqual(res['Location'], 'https://track.verified.example.com/api/v1/opens/track/')

    def test_unverified_and_unknown_hosts_get_400_on_every_path(self):
        for host in ('track.unverified.example.com', 'evil.example.com'):
            for path in ('/api/v1/clicks/track/', '/c/', '/api/v1/campaigns/', '/admin/'):
                with self.subTest(host=host, path=path):
                    res = self.client.get(path, HTTP_HOST=host)
                    self.assertEqual(res.status_code, 400)

    def test_domain_stops_working_when_verification_is_lost(self):
        Organization.objects.filter(pk=self.verified_org.pk).update(custom_tracking_domain_verified=False)
        res = self.client.get('/api/v1/opens/track/', HTTP_HOST='track.verified.example.com')
        self.assertEqual(res.status_code, 400)
