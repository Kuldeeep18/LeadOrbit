from rest_framework import serializers
from django.db.models import Q
from django.db import transaction
from uuid import UUID

from .models import Campaign, CampaignLead, ConnectedEmailAccount, SequenceStep, EmailTemplate

DELAY_UNIT_TO_MINUTES = {
    'minutes': 1,
    'hours': 60,
    'days': 1440,
}

CONDITION_TIME_TO_MINUTES = {
    '1 day': 1440,
    '2 days': 2880,
    '3 days': 4320,
    '1 week': 10080,
}


class SequenceStepSerializer(serializers.ModelSerializer):
    class Meta:
        model = SequenceStep
        fields = ['id', 'step_order', 'channel_type', 'delay_minutes', 'template_subject', 'template_body']


class CampaignSerializer(serializers.ModelSerializer):
    steps = serializers.SerializerMethodField()
    enrolled_count = serializers.IntegerField(source='leads_count', read_only=True)
    enrolled_lead_ids = serializers.SerializerMethodField()
    connected_account = serializers.SerializerMethodField()
    connected_account_id = serializers.UUIDField(write_only=True, required=False, allow_null=True)
    is_stale = serializers.SerializerMethodField()

    class Meta:
        model = Campaign
        fields = [
            'id',
            'name',
            'status',
            'settings',
            'steps',
            'enrolled_count',
            'enrolled_lead_ids',
            'sent_count',
            'open_count',
            'reply_count',
            'clicked_count',
            'bounced_count',
            'created_at',
            'connected_account',
            'connected_account_id',
            'is_stale',
        ]
        read_only_fields = ('sent_count', 'open_count', 'reply_count', 'clicked_count', 'bounced_count')

    def get_steps(self, obj):
        return SequenceStepSerializer(obj.steps.all(), many=True).data

    def get_enrolled_lead_ids(self, obj):
        return [str(lead_id) for lead_id in obj.enrolled_leads.values_list('lead_id', flat=True)]

    def get_connected_account(self, obj):
        if not obj.connected_account:
            return None
        return {
            'id': str(obj.connected_account_id),
            'email': obj.connected_account.email_address,
            'provider': obj.connected_account.provider,
        }

    def get_is_stale(self, obj):
        # Annotated in CampaignViewSet.get_queryset; objects not loaded through
        # it (for example right after create) are treated as not stale.
        return bool(getattr(obj, 'is_stale', False))

    def validate_settings(self, value):
        if value is None:
            return value
        if not isinstance(value, dict):
            raise serializers.ValidationError("Campaign settings must be an object.")
        if 'daily_limit' not in value or value['daily_limit'] is None:
            return value
        daily_limit = value['daily_limit']
        # Reject booleans explicitly because isinstance(True, int) is True in Python.
        if isinstance(daily_limit, bool) or not isinstance(daily_limit, int) or daily_limit < 1:
            raise serializers.ValidationError(
                {'daily_limit': 'daily_limit must be a positive integer.'}
            )
        return value

    def validate_connected_account_id(self, value):
        if value is None:
            return None
        request = self.context.get('request')
        org = getattr(getattr(request, 'user', None), 'organization', None)
        user = getattr(request, 'user', None)
        exists = ConnectedEmailAccount.objects.filter(
            id=value,
            organization=org,
        ).filter(
            Q(connected_by=user) |
            Q(connected_by__isnull=True, email_address__iexact=getattr(user, 'email', ''))
        ).exists()
        if not exists:
            raise serializers.ValidationError("Connected account not found for the current user.")
        return value

    @transaction.atomic
    def create(self, validated_data):
        connected_account_id = validated_data.pop('connected_account_id', None)
        steps_payload = self._extract_steps_payload()

        if steps_payload is not None:
            validated_data['settings'] = self._with_steps_in_settings(
                validated_data.get('settings'),
                steps_payload,
            )

        campaign = Campaign.objects.create(**validated_data)

        if connected_account_id is not None:
            campaign.connected_account_id = connected_account_id
            campaign.save(update_fields=['connected_account'])

        if steps_payload is not None:
            self._sync_sequence_steps(campaign, steps_payload)

        return campaign

    @transaction.atomic
    def update(self, instance, validated_data):
        instance = Campaign.objects.select_for_update().get(pk=instance.pk)
        steps_payload = self._extract_steps_payload()
        has_connected_account = 'connected_account_id' in self.initial_data
        connected_account_id = validated_data.pop('connected_account_id', None)

        if steps_payload is not None:
            validated_data['settings'] = self._with_steps_in_settings(
                validated_data.get('settings', instance.settings),
                steps_payload,
            )

        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        if has_connected_account and connected_account_id is not None:
            instance.sender_disconnected = False
        if has_connected_account:
            instance.connected_account_id = connected_account_id

        instance.save()

        if steps_payload is not None:
            self._sync_sequence_steps(instance, steps_payload)

        return instance

    def _extract_steps_payload(self):
        steps = self.initial_data.get('steps')
        if isinstance(steps, list):
            return steps

        settings = self.initial_data.get('settings')
        if isinstance(settings, dict):
            nested_steps = settings.get('steps')
            if isinstance(nested_steps, list):
                return nested_steps

        return None

    def _with_steps_in_settings(self, settings, steps_payload):
        value = settings.copy() if isinstance(settings, dict) else {}
        value['steps'] = steps_payload
        return value

    @transaction.atomic
    def _sync_sequence_steps(self, campaign, raw_steps):
        Campaign.objects.select_for_update().get(pk=campaign.pk)
        existing = list(SequenceStep.objects.select_for_update().filter(campaign=campaign))
        by_id = {step.pk: step for step in existing}
        by_order = {}
        for step in existing:
            by_order.setdefault(step.step_order, []).append(step)

        # Reserve explicit identities before resolving legacy positional payloads.
        reserved = set()
        matches = {}
        for index, raw in enumerate(raw_steps):
            if not isinstance(raw, dict):
                raise serializers.ValidationError({'steps': 'Each step must be an object.'})
            if raw.get('id') is None:
                continue
            try:
                step_id = UUID(str(raw['id']))
            except (ValueError, TypeError, AttributeError):
                raise serializers.ValidationError({'steps': 'Invalid step ID.'})
            if step_id not in by_id or step_id in reserved:
                raise serializers.ValidationError({'steps': 'Unknown or duplicate campaign step ID.'})
            reserved.add(step_id)
            matches[index] = by_id[step_id]

        retained = set(reserved)
        for index, raw in enumerate(raw_steps):
            step = matches.get(index)
            # Explicit null identifies a new step; omitted ID supports legacy clients.
            if step is None and 'id' not in raw:
                candidates = [item for item in by_order.get(index + 1, [])
                              if item.pk not in retained]
                if len(candidates) == 1:
                    step = candidates[0]
            normalized = self._normalize_step(raw, index)
            if step is None:
                step = SequenceStep.objects.create(
                    organization=campaign.organization, campaign=campaign, **normalized,
                )
            else:
                for field, value in normalized.items():
                    setattr(step, field, value)
                step.save(update_fields=list(normalized))
            retained.add(step.pk)

        removed = set(by_id) - retained
        if removed:
            # A null current_step on a runnable lead restarts the sequence.
            # Stop only leads whose current step was explicitly removed.
            CampaignLead.objects.filter(
                campaign=campaign, current_step_id__in=removed,
                status__in=['ENROLLED', 'ACTIVE', 'PAUSED'],
            ).update(status='SKIPPED', next_execution_time=None, ooo_resume_at=None)
            SequenceStep.objects.filter(campaign=campaign, pk__in=removed).delete()

        # Settings hold builder-only metadata; relational rows own identities.
        if getattr(campaign, '_prefetched_objects_cache', None):
            campaign._prefetched_objects_cache.pop('steps', None)

    def _normalize_step(self, raw_step, index):
        if not isinstance(raw_step, dict):
            raw_step = {}

        channel_type = (raw_step.get('channel_type') or raw_step.get('type') or 'EMAIL').upper()
        valid_channels = dict(SequenceStep.CHANNEL_CHOICES)
        if channel_type not in valid_channels:
            channel_type = 'MANUAL'

        delay_minutes = self._extract_delay_minutes(raw_step, channel_type)

        template_subject = (
            raw_step.get('template_subject')
            or raw_step.get('subject')
            or ''
        )
        template_body = (
            raw_step.get('template_body')
            or raw_step.get('body')
            or raw_step.get('description')
            or ''
        )

        return {
            'step_order': index + 1,
            'channel_type': channel_type,
            'delay_minutes': delay_minutes,
            'template_subject': template_subject,
            'template_body': template_body,
        }

    def _extract_delay_minutes(self, raw_step, channel_type):
        delay_minutes = self._coerce_int(raw_step.get('delay_minutes'))
        if delay_minutes is not None:
            return max(delay_minutes, 0)

        if channel_type.startswith('CONDITION_'):
            condition_time = str(raw_step.get('condition_time') or '').strip().lower()
            return CONDITION_TIME_TO_MINUTES.get(condition_time, CONDITION_TIME_TO_MINUTES['1 day'])

        delay_value = self._coerce_int(raw_step.get('delay_value'))
        delay_unit = (raw_step.get('delay_unit') or 'minutes').lower()
        multiplier = DELAY_UNIT_TO_MINUTES.get(delay_unit, 1)

        if delay_value is not None:
            return max(delay_value, 0) * multiplier

        if channel_type == 'WAIT':
            return DELAY_UNIT_TO_MINUTES['days']

        return 0

    def _coerce_int(self, value):
        try:
            if value is None or value == '':
                return None
            return int(value)
        except (TypeError, ValueError):
            return None


class EmailTemplateSerializer(serializers.ModelSerializer):
    class Meta:
        model = EmailTemplate
        fields = ['id', 'name', 'subject', 'body', 'category', 'usage_count', 'created_at']
        read_only_fields = ('usage_count', 'created_at')

class CampaignLeadSerializer(serializers.ModelSerializer):
    class Meta:
        model = CampaignLead
        fields = '__all__'

class SampleLeadSerializer(serializers.Serializer):
    first_name = serializers.CharField(max_length=100, required=False, allow_blank=True)
    last_name = serializers.CharField(max_length=100, required=False, allow_blank=True)
    company = serializers.CharField(max_length=255, required=False, allow_blank=True)
    email = serializers.EmailField(max_length=254, required=False, allow_blank=True)
    custom_variables = serializers.DictField(
        child=serializers.CharField(max_length=500, allow_blank=True, allow_null=True),
        required=False,
    )

    def validate_custom_variables(self, variables):
        if len(variables) > 25 or any(not key or len(key) > 64 for key in variables):
            raise serializers.ValidationError('Use at most 25 custom variables with names of 1–64 characters.')
        return variables


class StepPreviewSerializer(serializers.Serializer):
    step_id = serializers.UUIDField()
    sample_lead = SampleLeadSerializer(required=False)
    preview_digest = serializers.RegexField(r'^[0-9a-f]{64}$', required=False)

    def validate(self, attrs):
        unknown = set(self.initial_data) - set(self.fields)
        if unknown:
            # In particular, no caller-supplied recipient, From, CC or BCC.
            raise serializers.ValidationError({'detail': 'Only step_id, sample_lead and preview_digest are accepted.'})
        return attrs
