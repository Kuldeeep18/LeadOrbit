from datetime import datetime, timedelta, timezone as dt_timezone
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from campaigns.models import Campaign, CampaignLead, SequenceStep
from campaigns.tasks import (
    _execute_condition_reply_step,
    _handle_detected_campaign_reply,
    resume_ooo_paused_lead,
)
from leads.models import Lead
from tenants.models import Organization

User = get_user_model()


class ReplyCountAndMetricsTests(APITestCase):
    ANALYTICS_ENDPOINT = '/api/v1/analytics/dashboard/'
    FIXED_NOW = datetime(2026, 6, 15, 18, 30, 0, tzinfo=dt_timezone.utc)

    def setUp(self):
        self.organization = Organization.objects.create(name='Reply Metrics Org')
        self.user = User.objects.create_user(
            email='metrics@acme.test',
            password='StrongPass123!',
            organization=self.organization,
            role=User.ROLE_ADMIN,
            is_email_verified=True,
        )
        self.client.force_authenticate(self.user)
        self._lead_counter = 0

    def _create_lead(self):
        self._lead_counter += 1
        return Lead.objects.create(
            organization=self.organization,
            email=f'reply-lead-{self._lead_counter}@acme.test',
        )

    def _assert_all_metrics_consistent(self, campaign, expected_replied, *, expected_series_sum=None):
        """Assert cached counter, metrics endpoint, backfill command, and dashboard analytics all agree."""
        campaign.refresh_from_db()
        self.assertEqual(campaign.reply_count, expected_replied)

        metrics_res = self.client.get(f'/api/v1/campaigns/{campaign.id}/metrics/')
        self.assertEqual(metrics_res.status_code, status.HTTP_200_OK)
        self.assertEqual(metrics_res.data['replied'], expected_replied)

        # Verify backfill_campaign_counters reproduces the exact same reply_count
        Campaign.objects.filter(pk=campaign.pk).update(reply_count=99)
        call_command('backfill_campaign_counters', campaign_id=str(campaign.id), stdout=StringIO())
        campaign.refresh_from_db()
        self.assertEqual(campaign.reply_count, expected_replied)

        with patch('django.utils.timezone.now', return_value=self.FIXED_NOW):
            dash_res = self.client.get(f'{self.ANALYTICS_ENDPOINT}?days=7')
        self.assertEqual(dash_res.status_code, status.HTTP_200_OK)
        self.assertEqual(dash_res.data['replied'], expected_replied)
        camp_stat = next(c for c in dash_res.data['campaign_stats'] if c['id'] == str(campaign.id))
        self.assertEqual(camp_stat['replied'], expected_replied)
        series_total = sum(dash_res.data['time_series']['replied'])
        self.assertEqual(
            series_total,
            expected_replied if expected_series_sum is None else expected_series_sum,
        )

    @patch('campaigns.tasks.analyze_reply', return_value={'category': 'INTERESTED'})
    def test_stop_on_reply_false_counts_human_reply_while_active_and_finished(self, _classifier):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Continue On Reply Campaign',
            status='ACTIVE',
            settings={'stop_on_reply': False},
        )
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
        )

        reply_time = self.FIXED_NOW - timedelta(hours=2)
        _handle_detected_campaign_reply(
            clead,
            now=reply_time,
            reply_text='Sounds great, tell me more.',
        )

        clead.refresh_from_db()
        self.assertEqual(clead.status, 'ACTIVE')
        self.assertEqual(clead.last_replied_at, reply_time)
        self._assert_all_metrics_consistent(campaign, expected_replied=1)

        # Remains counted once the sequence completes and status becomes FINISHED.
        clead.status = 'FINISHED'
        clead.save(update_fields=['status'])
        self._assert_all_metrics_consistent(campaign, expected_replied=1)

    @patch('campaigns.tasks.analyze_reply', return_value={'category': 'INTERESTED'})
    @patch('campaigns.tasks._detect_reply_for_campaign_lead', return_value=(True, 'Sounds interesting, tell me more.'))
    def test_condition_reply_yes_branch_counts_human_reply(self, _detect_reply, _classifier):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Condition Reply Yes Branch Campaign',
            status='ACTIVE',
            settings={
                'stop_on_reply': True,
                'steps': [
                    {'type': 'EMAIL'},
                    {'type': 'CONDITION_REPLY', 'condition_time': '1 day'},
                    {'type': 'EMAIL', 'condition_branch': 'yes', 'condition_parent_index': 1},
                ],
            },
        )
        cond_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='CONDITION_REPLY',
            delay_minutes=60,
        )
        yes_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=3,
            channel_type='EMAIL',
            delay_minutes=0,
        )
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
            current_step=cond_step,
            next_execution_time=self.FIXED_NOW,
        )

        reply_time = self.FIXED_NOW - timedelta(hours=1)
        _execute_condition_reply_step(clead, cond_step, now=reply_time)

        clead.refresh_from_db()
        self.assertEqual(clead.status, 'ACTIVE')
        self.assertEqual(clead.current_step_id, yes_step.id)
        self.assertEqual(clead.last_replied_at, reply_time)
        self._assert_all_metrics_consistent(campaign, expected_replied=1)

        # Remains counted after finishing the Yes branch.
        clead.status = 'FINISHED'
        clead.current_step = None
        clead.save(update_fields=['status', 'current_step'])
        self._assert_all_metrics_consistent(campaign, expected_replied=1)

    @patch('campaigns.tasks.analyze_reply', return_value={'category': 'OUT_OF_OFFICE'})
    @patch('campaigns.tasks.resume_ooo_paused_lead.apply_async')
    def test_ooo_reply_pause_is_not_counted_as_human_reply(self, _schedule, _classifier):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='OOO Exclusion Campaign',
            status='ACTIVE',
        )
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
        )

        ooo_time = self.FIXED_NOW - timedelta(hours=3)
        _handle_detected_campaign_reply(
            clead,
            now=ooo_time,
            reply_text='I am out of office until next week.',
        )

        clead.refresh_from_db()
        self.assertEqual(clead.status, 'PAUSED')
        self.assertIsNotNone(clead.ooo_resume_at)
        self.assertEqual(clead.last_replied_at, ooo_time)
        self._assert_all_metrics_consistent(campaign, expected_replied=0)

    def test_mixed_replies_and_legacy_replied_status_aggregation(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Mixed Reply Campaign',
            status='ACTIVE',
            settings={'stop_on_reply': False},
        )
        recent = self.FIXED_NOW - timedelta(hours=4)

        # 1. Standard REPLIED lead with timestamp
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='REPLIED',
            last_replied_at=recent,
            last_human_reply_at=recent,
        )
        # 2. Legacy REPLIED lead without last_replied_at timestamp (counts in totals, not time-series)
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='REPLIED',
            last_replied_at=None,
        )
        # 3. Active lead with human reply (stop_on_reply=False)
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
            last_replied_at=recent,
            last_human_reply_at=recent,
            reply_classification='INTERESTED',
        )
        # 4. Finished lead with human reply (CONDITION_REPLY Yes branch completed)
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='FINISHED',
            last_replied_at=recent,
            last_human_reply_at=recent,
        )
        # 7. Lead whose only reply was OOO and that has since resumed (must NOT be counted)
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
            last_replied_at=recent,
            ooo_resume_at=None,
        )
        # 5. OOO-paused lead (must NOT be counted)
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='PAUSED',
            last_replied_at=recent,
            ooo_resume_at=self.FIXED_NOW + timedelta(days=7),
        )
        # 6. Active lead with no reply (must NOT be counted)
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
        )

        # 4 human replies total; 3 of them have last_replied_at within the 7-day window.
        self._assert_all_metrics_consistent(
            campaign,
            expected_replied=4,
            expected_series_sum=3,
        )

    @patch('campaigns.tasks.analyze_reply', return_value={'category': 'INTERESTED'})
    def test_ooo_paused_lead_that_later_sends_human_reply_is_counted(self, _classifier):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='OOO Then Human Reply Campaign',
            status='ACTIVE',
            settings={'stop_on_reply': False},
        )
        ooo_time = self.FIXED_NOW - timedelta(days=1)
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='PAUSED',
            last_replied_at=ooo_time,
            ooo_resume_at=self.FIXED_NOW + timedelta(days=6),
        )
        self._assert_all_metrics_consistent(campaign, expected_replied=0)

        human_reply_time = self.FIXED_NOW - timedelta(hours=1)
        _handle_detected_campaign_reply(
            clead,
            now=human_reply_time,
            reply_text='Back early, happy to chat this week!',
        )
        clead.refresh_from_db()
        self.assertEqual(clead.reply_classification, 'INTERESTED')
        self._assert_all_metrics_consistent(campaign, expected_replied=1)

    def test_manually_paused_lead_with_human_reply_stays_counted(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Manual Pause Reply Campaign',
            status='ACTIVE',
            settings={'stop_on_reply': False},
        )
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='PAUSED',
            last_replied_at=self.FIXED_NOW - timedelta(hours=2),
            last_human_reply_at=self.FIXED_NOW - timedelta(hours=2),
            ooo_resume_at=None,
        )
        self._assert_all_metrics_consistent(campaign, expected_replied=1)

    @patch('campaigns.tasks.analyze_reply', return_value={'category': 'OUT_OF_OFFICE'})
    @patch('campaigns.tasks.resume_ooo_paused_lead.apply_async')
    def test_ooo_only_reply_stays_uncounted_after_resume(self, _schedule, _classifier):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='OOO Resume Campaign',
            status='ACTIVE',
        )
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
        )

        ooo_time = self.FIXED_NOW - timedelta(days=7)
        _handle_detected_campaign_reply(
            clead,
            now=ooo_time,
            reply_text='I am out of office until next week.',
        )
        clead.refresh_from_db()
        self.assertEqual(clead.status, 'PAUSED')
        self._assert_all_metrics_consistent(campaign, expected_replied=0)

        result = resume_ooo_paused_lead.run(str(clead.pk), clead.ooo_resume_at.isoformat())
        self.assertEqual(result['status'], 'resumed')
        clead.refresh_from_db()
        self.assertEqual(clead.status, 'ACTIVE')
        self.assertIsNone(clead.ooo_resume_at)
        self.assertEqual(clead.last_replied_at, ooo_time)
        self.assertIsNone(clead.last_human_reply_at)
        self._assert_all_metrics_consistent(campaign, expected_replied=0)

        # Removing the paused step (SKIPPED, ooo_resume_at cleared) must not count it either.
        clead.status = 'SKIPPED'
        clead.save(update_fields=['status'])
        self._assert_all_metrics_consistent(campaign, expected_replied=0)

    @patch('campaigns.tasks._detect_reply_for_campaign_lead', return_value=True)
    def test_resumed_ooo_lead_reaching_condition_reply_step_stays_uncounted(self, _detect_reply):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='OOO Resume Condition Reply Campaign',
            status='ACTIVE',
            settings={
                'steps': [
                    {'type': 'EMAIL'},
                    {'type': 'CONDITION_REPLY', 'condition_time': '1 day'},
                    {'type': 'EMAIL', 'condition_branch': 'yes', 'condition_parent_index': 1},
                ],
            },
        )
        cond_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='CONDITION_REPLY',
            delay_minutes=60,
        )
        SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=3,
            channel_type='EMAIL',
            delay_minutes=0,
        )
        # Resumed after an OOO reply: last_replied_at is kept, no human reply recorded.
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
            current_step=cond_step,
            last_replied_at=self.FIXED_NOW - timedelta(days=7),
        )

        _execute_condition_reply_step(clead, cond_step, now=self.FIXED_NOW)

        clead.refresh_from_db()
        self.assertIsNone(clead.last_human_reply_at)
        self._assert_all_metrics_consistent(campaign, expected_replied=0)

    @patch('campaigns.tasks.analyze_reply', return_value={'category': 'INTERESTED'})
    @patch('campaigns.tasks.resume_ooo_paused_lead.apply_async')
    def test_ooo_reply_then_resume_then_human_reply_is_counted(self, _schedule, _classifier):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='OOO Resume Then Human Reply Campaign',
            status='ACTIVE',
            settings={'stop_on_reply': False},
        )
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
        )
        with patch('campaigns.tasks.analyze_reply', return_value={'category': 'OUT_OF_OFFICE'}):
            _handle_detected_campaign_reply(
                clead,
                now=self.FIXED_NOW - timedelta(days=7),
                reply_text='I am out of office.',
            )
        clead.refresh_from_db()
        resume_ooo_paused_lead.run(str(clead.pk), clead.ooo_resume_at.isoformat())
        self._assert_all_metrics_consistent(campaign, expected_replied=0)

        clead.refresh_from_db()
        human_reply_time = self.FIXED_NOW - timedelta(hours=1)
        _handle_detected_campaign_reply(
            clead,
            now=human_reply_time,
            reply_text='Back now, happy to chat.',
        )
        clead.refresh_from_db()
        self.assertEqual(clead.last_human_reply_at, human_reply_time)
        self._assert_all_metrics_consistent(campaign, expected_replied=1)

    def _make_condition_reply_campaign(self, name, *, yes_branch):
        steps = [
            {'type': 'EMAIL'},
            {'type': 'CONDITION_REPLY', 'condition_time': '1 day'},
        ]
        if yes_branch:
            steps.append({'type': 'EMAIL', 'condition_branch': 'yes', 'condition_parent_index': 1})
        campaign = Campaign.objects.create(
            organization=self.organization,
            name=name,
            status='ACTIVE',
            settings={'stop_on_reply': True, 'steps': steps},
        )
        cond_step = SequenceStep.objects.create(
            organization=self.organization,
            campaign=campaign,
            step_order=2,
            channel_type='CONDITION_REPLY',
            delay_minutes=60,
        )
        if yes_branch:
            SequenceStep.objects.create(
                organization=self.organization,
                campaign=campaign,
                step_order=3,
                channel_type='EMAIL',
                delay_minutes=0,
            )
        return campaign, cond_step

    @patch('campaigns.tasks._detect_reply_for_campaign_lead', return_value=True)
    def test_resumed_ooo_lead_marked_replied_by_condition_step_stays_uncounted(self, _detect_reply):
        campaign, cond_step = self._make_condition_reply_campaign('OOO Resume No Yes Branch', yes_branch=False)
        # Resumed after an OOO-only reply, then reaches CONDITION_REPLY with stop_on_reply enabled.
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
            current_step=cond_step,
            last_replied_at=self.FIXED_NOW - timedelta(days=7),
        )

        _execute_condition_reply_step(clead, cond_step, now=self.FIXED_NOW)

        clead.refresh_from_db()
        self.assertEqual(clead.status, 'REPLIED')
        self.assertIsNone(clead.last_human_reply_at)
        self._assert_all_metrics_consistent(campaign, expected_replied=0)

    def _run_condition_step_with_gmail_reply(self, reply_text, *, yes_branch):
        from campaigns.models import ConnectedEmailAccount

        campaign, cond_step = self._make_condition_reply_campaign(
            f'Direct Lookup {reply_text[:10]} {yes_branch}', yes_branch=yes_branch,
        )
        account = ConnectedEmailAccount.objects.create(
            organization=self.organization,
            email_address=f'sender-{self._lead_counter}@example.test',
            provider='GOOGLE',
        )
        campaign.connected_account = account
        campaign.save(update_fields=['connected_account'])
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
            current_step=cond_step,
            last_sent_message_id='sent-message',
        )
        with patch('campaigns.tasks.check_for_replies', return_value={'sent-message': {'id': 'r-1', 'text': reply_text}}):
            _execute_condition_reply_step(clead, cond_step, now=self.FIXED_NOW - timedelta(hours=1))
        clead.refresh_from_db()
        return campaign, clead

    @override_settings(ENABLE_AUTO_REPLY_DETECTION=False)
    @patch('campaigns.tasks.analyze_reply', return_value={'category': 'OUT_OF_OFFICE'})
    def test_condition_step_direct_lookup_of_ooo_reply_is_not_counted(self, _classifier):
        campaign, clead = self._run_condition_step_with_gmail_reply(
            'I am away until next week.', yes_branch=True,
        )
        self.assertIsNotNone(clead.last_replied_at)
        self.assertIsNone(clead.last_human_reply_at)
        self._assert_all_metrics_consistent(campaign, expected_replied=0)

    @override_settings(ENABLE_AUTO_REPLY_DETECTION=False)
    @patch('campaigns.tasks.analyze_reply', return_value={'category': 'INTERESTED'})
    def test_condition_step_direct_lookup_of_human_reply_is_counted(self, _classifier):
        campaign, clead = self._run_condition_step_with_gmail_reply(
            'Interested, please send details.', yes_branch=True,
        )
        self.assertIsNotNone(clead.last_human_reply_at)
        self._assert_all_metrics_consistent(campaign, expected_replied=1)

    @patch('campaigns.tasks.analyze_reply', return_value={'category': 'OUT_OF_OFFICE'})
    @patch('campaigns.tasks.resume_ooo_paused_lead.apply_async')
    def test_later_ooo_message_keeps_earlier_unclassified_human_reply_counted(self, _schedule, _classifier):
        campaign, clead = self._make_condition_reply_campaign('Human Then OOO', yes_branch=True)
        human_time = self.FIXED_NOW - timedelta(days=2)
        clead = CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
            last_replied_at=human_time,
            # Recorded by the direct condition lookup, which stores no classification.
            last_human_reply_at=human_time,
        )
        self._assert_all_metrics_consistent(campaign, expected_replied=1)

        _handle_detected_campaign_reply(
            clead,
            now=self.FIXED_NOW - timedelta(hours=1),
            reply_text='I am out of office.',
        )
        clead.refresh_from_db()
        self.assertEqual(clead.last_human_reply_at, human_time)
        self._assert_all_metrics_consistent(campaign, expected_replied=1, expected_series_sum=1)

    def test_dashboard_series_uses_human_reply_day_when_later_ooo_arrives(self):
        campaign = Campaign.objects.create(
            organization=self.organization,
            name='Human Reply Day Campaign',
            status='ACTIVE',
        )
        human_time = self.FIXED_NOW - timedelta(days=3)
        CampaignLead.objects.create(
            organization=self.organization,
            campaign=campaign,
            lead=self._create_lead(),
            status='ACTIVE',
            last_human_reply_at=human_time,
            # A later OOO message moved last_replied_at forward.
            last_replied_at=self.FIXED_NOW - timedelta(hours=1),
        )
        with patch('django.utils.timezone.now', return_value=self.FIXED_NOW):
            dash_res = self.client.get(f'{self.ANALYTICS_ENDPOINT}?days=7')
        self.assertEqual(dash_res.status_code, status.HTTP_200_OK)
        series = dict(zip(dash_res.data['time_series']['labels'], dash_res.data['time_series']['replied']))
        self.assertEqual(series[human_time.date().isoformat()], 1)
        self.assertEqual(series[(self.FIXED_NOW - timedelta(hours=1)).date().isoformat()], 0)

    @override_settings(ENABLE_AUTO_REPLY_DETECTION=False, AI_PROVIDER='none')
    def test_condition_step_direct_lookup_of_ooo_reply_without_ai_is_not_counted(self):
        campaign, clead = self._run_condition_step_with_gmail_reply(
            'I am away until next week.', yes_branch=True,
        )
        self.assertIsNone(clead.last_human_reply_at)
        self._assert_all_metrics_consistent(campaign, expected_replied=0)

    @override_settings(ENABLE_AUTO_REPLY_DETECTION=False, AI_PROVIDER='none')
    def test_condition_step_direct_lookup_of_empty_snippet_is_counted(self):
        campaign, clead = self._run_condition_step_with_gmail_reply('', yes_branch=False)
        self.assertEqual(clead.status, 'REPLIED')
        self.assertIsNotNone(clead.last_human_reply_at)
        self._assert_all_metrics_consistent(campaign, expected_replied=1)
