import uuid
from django.db import models
from tenants.middleware import get_current_tenant, in_tenant_request

class Organization(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    billing_plan = models.CharField(max_length=50, default='FREE')
    created_at = models.DateTimeField(auto_now_add=True)
    gemini_api_key = models.CharField(max_length=255, blank=True, null=True)
    enable_ai_personalization = models.BooleanField(default=True)
    global_daily_send_limit = models.PositiveIntegerField(
        default=1000,
        help_text="Maximum emails sent per day across all campaigns of this organization",
    )
    webhook_url = models.URLField(blank=True, default='')
    webhook_secret = models.CharField(max_length=128, blank=True, default='')
    custom_tracking_domain = models.CharField(
        max_length=253,
        blank=True,
        null=True,
        unique=True,
    )
    custom_tracking_domain_verified = models.BooleanField(default=False)
    custom_tracking_domain_verified_at = models.DateTimeField(blank=True, null=True)

    def save(self, *args, **kwargs):
        if self.custom_tracking_domain is not None:
            normalized = self.custom_tracking_domain.strip().rstrip('.').lower()
            self.custom_tracking_domain = normalized or None

        reset_verification = False
        if self.custom_tracking_domain is None:
            reset_verification = True
        elif not self._state.adding:
            previous = (
                Organization.objects.filter(pk=self.pk)
                .values_list('custom_tracking_domain', flat=True)
                .first()
            )
            if previous != self.custom_tracking_domain:
                reset_verification = True

        if reset_verification:
            self.custom_tracking_domain_verified = False
            self.custom_tracking_domain_verified_at = None
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = list(
                    set(kwargs['update_fields'])
                    | {'custom_tracking_domain_verified', 'custom_tracking_domain_verified_at'}
                )

        super().save(*args, **kwargs)

    def __str__(self):
        return self.name

class TenantManager(models.Manager):
    def all_tenants(self):
        """Explicit access for trusted workers and validated public callbacks."""
        return super().get_queryset()

    def get_queryset(self):
        qs = super().get_queryset()
        tenant = get_current_tenant()
        if tenant is not None:
            return qs.filter(organization=tenant)
        # Preserve standalone ORM usage for management commands and fixtures.
        return qs.none() if in_tenant_request() else qs

class TenantModel(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self.organization_id:
            tenant = get_current_tenant()
            if tenant:
                self.organization = tenant
            else:
                raise ValueError("TenantModel must be saved within a tenant context (or organization must be explicitly set).")
        super().save(*args, **kwargs)
