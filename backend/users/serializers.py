from django.conf import settings as django_settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from rest_framework import serializers
from .models import User
from tenants.models import Organization

class OrganizationSerializer(serializers.ModelSerializer):
    # The Gemini key and webhook secret are secrets: members only learn whether one is saved.
    has_gemini_api_key = serializers.SerializerMethodField()
    has_webhook_secret = serializers.SerializerMethodField()
    tracking_cname_target = serializers.SerializerMethodField()

    class Meta:
        model = Organization
        fields = [
            'id',
            'name',
            'billing_plan',
            'created_at',
            'enable_ai_personalization',
            'has_gemini_api_key',
            'webhook_url',
            'has_webhook_secret',
            'custom_tracking_domain',
            'custom_tracking_domain_verified',
            'custom_tracking_domain_verified_at',
            'tracking_cname_target',
        ]
        read_only_fields = [
            'custom_tracking_domain_verified',
            'custom_tracking_domain_verified_at',
        ]

    def get_has_gemini_api_key(self, obj):
        return bool(obj.gemini_api_key)

    def get_has_webhook_secret(self, obj):
        return bool(obj.webhook_secret)

    def get_tracking_cname_target(self, obj):
        return getattr(django_settings, 'TRACKING_CNAME_TARGET', '') or ''

class UserSerializer(serializers.ModelSerializer):
    organization = OrganizationSerializer(read_only=True)
    class Meta:
        model = User
        fields = ['id', 'email', 'role', 'organization', 'is_active', 'is_email_verified']

class RegisterSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    password = serializers.CharField(write_only=True)
    organization_name = serializers.CharField(max_length=255)

    def validate_email(self, value):
        value = value.strip().lower()
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError('A user with this email already exists.')
        return value

    def validate_organization_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Organization name cannot be blank.')
        return value

    def validate(self, attrs):
        candidate = User(email=attrs['email'])
        try:
            validate_password(attrs['password'], candidate)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({'password': list(exc.messages)})
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        org = Organization.objects.create(name=validated_data['organization_name'])
        user = User.objects.create_user(
            email=validated_data['email'],
            password=validated_data['password'],
            organization=org,
            role='ADMIN',  # First user in org is admin
            is_email_verified=False,
        )
        return user


TEAM_ROLES = (User.ROLE_ADMIN, User.ROLE_MANAGER, User.ROLE_MEMBER)


class TeamMemberSerializer(serializers.ModelSerializer):
    role = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ('id', 'email', 'role', 'is_active', 'is_email_verified', 'created_at')
        read_only_fields = fields

    def get_role(self, obj):
        from .permissions import get_effective_role

        return get_effective_role(obj)


class TeamInviteSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    role = serializers.ChoiceField(choices=TEAM_ROLES, default=User.ROLE_MEMBER)

    def validate_email(self, value):
        return value.lower()


class TeamRoleSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=TEAM_ROLES)


class AcceptTeamInviteSerializer(serializers.Serializer):
    token = serializers.CharField(max_length=2048, write_only=True)
    password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=128)
