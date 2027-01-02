import re

from rest_framework import serializers
from django.core.exceptions import ValidationError as DjangoValidationError

from .domain_blocking import email_domain_error, load_blocked_domains
from .models import BlockedDomain, Lead, LeadImportJob, LeadScrapeJob, Tag, LeadTag, validate_domain

# Matches common phone formats: +1234567890, (123) 456-7890, 123-456-7890,
# 123.456.7890, 123 456 7890, +1 (123) 456-7890, +1-123-456-7890,
# +33 6 12 34 56 78, etc.
PHONE_REGEX = re.compile(
    r'^(?:\+?\d{1,3}[\s\-]?)?'    # optional country code with its separator
    r'(?:\(\d{1,4}\)|\d{1,4})'    # area code: fully parenthesized or plain
    r'(?:[\s.\-]?\d{1,4}){1,5}$'  # remaining digit groups (1-5 groups)
)
HEX_COLOR_REGEX = re.compile(r'^#[0-9a-fA-F]{6}\Z')


def _request_organization(serializer):
    request = serializer.context.get('request')
    return getattr(getattr(request, 'user', None), 'organization', None)


class TagSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tag
        fields = ['id', 'name', 'color']
        extra_kwargs = {
            'color': {'trim_whitespace': False},
        }

    def validate_name(self, value):
        value = value.strip()
        organization = _request_organization(self)
        if organization is not None:
            duplicates = Tag.objects.filter(organization=organization, name__iexact=value)
            if self.instance is not None:
                duplicates = duplicates.exclude(pk=self.instance.pk)
            if duplicates.exists():
                raise serializers.ValidationError('A tag with this name already exists.')
        return value

    def validate_color(self, value):
        if not HEX_COLOR_REGEX.match(value):
            raise serializers.ValidationError(
                'Color must be a 6-digit hex color code starting with # (e.g. #6366f1).'
            )
        return value


class LeadSerializer(serializers.ModelSerializer):
    tags = serializers.SerializerMethodField()
    # Write-only field: accept a list of Tag UUIDs to set on the lead.
    tag_ids = serializers.ListField(
        child=serializers.UUIDField(),
        write_only=True,
        required=False,
        help_text='List of Tag UUIDs to assign to this lead (replaces existing tags).',
    )

    class Meta:
        model = Lead
        fields = [
            'id', 'email', 'first_name', 'last_name', 'company', 'phone',
            'linkedin_url', 'custom_data', 'custom_variables',
            'global_unsubscribe', 'score', 'tags', 'tag_ids', 'created_at',
        ]
        read_only_fields = ['organization', 'score']

    def validate(self, attrs):
        attrs = super().validate(attrs)

        string_fields = [
            'email', 'first_name', 'last_name',
            'company', 'phone', 'linkedin_url',
        ]

        for field in string_fields:
            value = attrs.get(field)
            if isinstance(value, str):
                attrs[field] = value.strip()

        return attrs

    def validate_phone(self, value):
        """Reject phone numbers that don't look like a real phone number."""
        if not value:
            return value
        value = value.strip()
        if not PHONE_REGEX.match(value):
            raise serializers.ValidationError(
                'Enter a valid phone number (e.g. +1234567890 or (123) 456-7890).'
            )
        return value

    def validate_email(self, value):
        # Checked here so a duplicate is a 400, not an IntegrityError (500) from the
        # (organization, email) constraint; case-insensitive so one person isn't emailed twice.
        organization = _request_organization(self)
        if organization is not None:
            duplicates = Lead.objects.filter(organization=organization, email__iexact=value)
            if self.instance is not None:
                duplicates = duplicates.exclude(pk=self.instance.pk)
            if duplicates.exists():
                raise serializers.ValidationError('A lead with this email already exists.')
            # The edit form resends the stored email even when only other fields change.
            if self.instance is not None and value == self.instance.email:
                return value
            domain_error = email_domain_error(value, load_blocked_domains(organization))
            if domain_error:
                raise serializers.ValidationError(domain_error)
        return value

    def get_tags(self, obj):
        # LeadViewSet prefetches lead_tags__tag, so listing leads doesn't query per lead.
        return TagSerializer([link.tag for link in obj.lead_tags.all()], many=True).data

    def _set_tags(self, lead, tag_ids):
        """Replace the lead's tags with the given list of Tag UUIDs."""
        org = lead.organization
        tags = Tag.objects.filter(id__in=tag_ids, organization=org)
        # Remove tags not in the new set
        LeadTag.objects.filter(lead=lead).exclude(tag__in=tags).delete()
        # Add new tags that are not already assigned
        existing_tag_ids = set(
            LeadTag.objects.filter(lead=lead).values_list('tag_id', flat=True)
        )
        for tag in tags:
            if tag.id not in existing_tag_ids:
                LeadTag.objects.create(lead=lead, tag=tag, organization=org)

    def create(self, validated_data):
        tag_ids = validated_data.pop('tag_ids', None)
        lead = super().create(validated_data)
        if tag_ids is not None:
            self._set_tags(lead, tag_ids)
        return lead

    def update(self, instance, validated_data):
        tag_ids = validated_data.pop('tag_ids', None)
        lead = super().update(instance, validated_data)
        if tag_ids is not None:
            self._set_tags(lead, tag_ids)
        return lead


class LeadImportJobSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeadImportJob
        fields = [
            'id',
            'filename',
            'total_rows',
            'imported_count',
            'failed_count',
            'error_log',
            'created_at',
        ]
        read_only_fields = fields

class BlockedDomainSerializer(serializers.ModelSerializer):
    class Meta:
        model = BlockedDomain
        fields = ['id', 'domain', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_domain(self, value):
        try:
            return validate_domain(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages)

    def validate(self, attrs):
        request = self.context.get('request')
        organization = getattr(getattr(request, 'user', None), 'organization', None)
        domain = attrs.get('domain', getattr(self.instance, 'domain', None))

        if organization and domain:
            existing = BlockedDomain.objects.filter(
                organization=organization,
                domain__iexact=domain,
            )
            if self.instance:
                existing = existing.exclude(id=self.instance.id)
            if existing.exists():
                raise serializers.ValidationError({'domain': 'This domain is already blocked.'})

        return attrs


class LeadScrapeJobSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeadScrapeJob
        fields = [
            'id',
            'query',
            'limit',
            'sources',
            'status',
            'leads_found',
            'progress_message',
            'error_message',
            'started_at',
            'completed_at',
            'created_at',
        ]
        read_only_fields = fields


class LeadScrapeCreateSerializer(serializers.Serializer):
    ALLOWED_SOURCES = ('google_maps', 'yellowpages', 'web_search')

    query = serializers.CharField(max_length=255, trim_whitespace=True)
    limit = serializers.IntegerField(min_value=1, max_value=200, default=50)
    sources = serializers.ListField(
        child=serializers.ChoiceField(choices=ALLOWED_SOURCES),
        required=False,
        default=list,
    )

    def validate_query(self, value):
        if not value or len(value.strip()) < 2:
            raise serializers.ValidationError('Search query must be at least 2 characters.')
        return value.strip()

    def validate_sources(self, value):
        # Each source is scraped once; keep the order the caller asked for.
        return list(dict.fromkeys(value))
