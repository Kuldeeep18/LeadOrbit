import uuid

from django.db.models import Q
from django.utils.dateparse import parse_date
from rest_framework import viewsets, parsers, status
from rest_framework.views import APIView
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.decorators import action
from rest_framework.response import Response
from tenants.throttles import TenantAIThrottle, TenantRateThrottle
from users.permissions import IsOrgManager
# Maximum allowed CSV upload size (10 MB)
MAX_CSV_UPLOAD_SIZE = 10 * 1024 * 1024

from .models import BlockedDomain, Lead, LeadImportJob, Tag, LeadTag
from .serializers import BlockedDomainSerializer, LeadImportJobSerializer, LeadSerializer, TagSerializer


MAX_CSV_IMPORT_BYTES = 10 * 1024 * 1024


def _decode_csv_upload(raw):
    """Excel saves "CSV UTF-8" with a byte-order mark and plain "CSV" in the Windows code page."""
    for encoding in ('utf-8-sig', 'cp1252'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode('latin-1')


def _parse_tag_id(raw_tag_id):
    try:
        return uuid.UUID(raw_tag_id)
    except ValueError:
        raise ValidationError({'tags': f'Invalid tag UUID: "{raw_tag_id}".'})


def _parse_date_param(params, field_name):
    raw_value = params.get(field_name, '').strip()
    if not raw_value:
        return None
    try:
        parsed = parse_date(raw_value)
    except ValueError:
        parsed = None
    if parsed is None:
        raise ValidationError({field_name: 'Invalid date format. Expected YYYY-MM-DD.'})
    return parsed


class LeadImportJobPagination(PageNumberPagination):
    page_size = 10


class LeadViewSet(viewsets.ModelViewSet):
    serializer_class = LeadSerializer
    queryset = Lead.objects.all()
    throttle_classes = (TenantRateThrottle,)
    manager_actions = frozenset({
        'create',
        'update',
        'partial_update',
        'destroy',
        'delete_all',
        'import_csv',
        'assign_tags',
    })

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.action in self.manager_actions:
            permissions.append(IsOrgManager())
        return permissions

    def get_queryset(self):
        """
        Returns leads scoped to the current user's organization.

        Supported query parameters (Issue #244):
          ?tags=uuid1,uuid2         — leads that have ALL of the given tags
          ?created_after=YYYY-MM-DD — leads created on or after this date
          ?created_before=YYYY-MM-DD — leads created on or before this date
          ?status=active|unsubscribed — filter by subscription status
          ?search=<text>            — filter by name / email / company
        """
        qs = Lead.objects.filter(organization=self.request.user.organization).prefetch_related('lead_tags__tag')
        params = self.request.query_params

        # ── Tag filter ──────────────────────────────────────────────────────
        raw_tags = params.get('tags', '').strip()
        if raw_tags:
            tag_ids = [_parse_tag_id(t.strip()) for t in raw_tags.split(',') if t.strip()]
            for tag_id in tag_ids:
                qs = qs.filter(lead_tags__tag__id=tag_id)

        # ── Date range ──────────────────────────────────────────────────────
        parsed_after = _parse_date_param(params, 'created_after')
        if parsed_after is not None:
            qs = qs.filter(created_at__date__gte=parsed_after)

        parsed_before = _parse_date_param(params, 'created_before')
        if parsed_before is not None:
            qs = qs.filter(created_at__date__lte=parsed_before)

        # ── Status (pipeline stage) ──────────────────────────────────────────
        status_param = params.get('status', '').strip().lower()
        if status_param == 'active':
            qs = qs.filter(global_unsubscribe=False)
        elif status_param == 'unsubscribed':
            qs = qs.filter(global_unsubscribe=True)

        # ── Text search ──────────────────────────────────────────────────────
        search = params.get('search', '').strip()
        if search:
            qs = qs.filter(
                Q(first_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(email__icontains=search)
                | Q(company__icontains=search)
            )

        return qs.distinct()

    def perform_create(self, serializer):
        serializer.save(organization=self.request.user.organization)

    @action(detail=False, methods=['delete'], url_path='delete-all')
    def delete_all(self, request):
        deleted_count, _ = self.get_queryset().delete()
        return Response(
            {"message": f"Successfully deleted {deleted_count} leads."},
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=['post'], parser_classes=[parsers.MultiPartParser])
    def import_csv(self, request):
        file_obj = request.FILES.get('file')
        if not file_obj:
            return Response({"error": "No file provided"}, status=status.HTTP_400_BAD_REQUEST)
        if file_obj.size > MAX_CSV_IMPORT_BYTES:
            return Response(
                {"error": f"CSV file is too large (max {MAX_CSV_IMPORT_BYTES // (1024 * 1024)} MB)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if file_obj.size > MAX_CSV_UPLOAD_SIZE:
            return Response(
                {"error": "CSV file exceeds the 10 MB limit."},status=status.HTTP_400_BAD_REQUEST,
            )
        job = LeadImportJob.objects.create(
            organization=request.user.organization,
            filename=file_obj.name or 'lead-import.csv',
        )
        # Trigger async celery task
        from .tasks import import_leads_from_csv
        file_contents = _decode_csv_upload(file_obj.read())

        # Ensure we pass the organization to the task
        import_leads_from_csv.delay(file_contents, request.user.organization.id, str(job.id))

        return Response(
            {
                "message": "File received. Processing in background.",
                "filename": file_obj.name,
                "job_id": str(job.id),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @action(detail=True, methods=['post'], url_path='tags')
    def assign_tags(self, request, pk=None):
        """
        POST /api/v1/leads/{id}/tags/
        Body: {"tag_ids": ["uuid1", "uuid2", ...]}

        Replaces the lead's full tag set with the provided UUIDs.
        Tags not belonging to the same organization are silently ignored.
        """
        lead = self.get_object()
        raw_ids = request.data.get('tag_ids', [])
        if not isinstance(raw_ids, list):
            return Response(
                {"error": "'tag_ids' must be a list of UUIDs."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        tag_ids = [_parse_tag_id(str(raw_id)) for raw_id in raw_ids]

        org = request.user.organization
        tags = Tag.objects.filter(id__in=tag_ids, organization=org)

        # Remove tags not in the new set
        LeadTag.objects.filter(lead=lead).exclude(tag__in=tags).delete()

        # Add tags not yet assigned
        existing_tag_ids = set(
            LeadTag.objects.filter(lead=lead).values_list('tag_id', flat=True)
        )
        for tag in tags:
            if tag.id not in existing_tag_ids:
                LeadTag.objects.create(lead=lead, tag=tag, organization=org)

        # Return the updated tag list
        updated_tags = Tag.objects.filter(tagged_leads__lead=lead)
        return Response(TagSerializer(updated_tags, many=True).data, status=status.HTTP_200_OK)


class LeadImportJobViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = LeadImportJobSerializer
    pagination_class = LeadImportJobPagination
    queryset = LeadImportJob.objects.all()

    def get_queryset(self):
        return LeadImportJob.objects.filter(organization=self.request.user.organization).order_by('-created_at')

class TagViewSet(viewsets.ModelViewSet):
    serializer_class = TagSerializer
    queryset = Tag.objects.all()
    manager_actions = frozenset({'create', 'update', 'partial_update', 'destroy'})

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.action in self.manager_actions:
            permissions.append(IsOrgManager())
        return permissions

    def get_queryset(self):
        return Tag.objects.filter(organization=self.request.user.organization)

    def perform_create(self, serializer):
        serializer.save(organization=self.request.user.organization)


class BlockedDomainViewSet(viewsets.ModelViewSet):
    serializer_class = BlockedDomainSerializer
    queryset = BlockedDomain.objects.all()

    def get_queryset(self):
        return BlockedDomain.objects.filter(organization=self.request.user.organization)

    def perform_create(self, serializer):
        serializer.save(organization=self.request.user.organization)


class LeadScrapeStartView(APIView):
    """POST /api/v1/leads/scrape/ — Start an AI browser lead-scraping job."""

    throttle_classes = (TenantRateThrottle, TenantAIThrottle)
    COOLDOWN_SECONDS = 300  # 5 minutes between scrape jobs per organization

    def post(self, request):
        from datetime import timedelta
        from django.utils import timezone
        from .models import LeadScrapeJob
        from .serializers import LeadScrapeCreateSerializer, LeadScrapeJobSerializer
        from .tasks import scrape_leads_task

        org = request.user.organization

        if LeadScrapeJob.objects.filter(
            organization=org,
            status__in=['PENDING', 'RUNNING'],
        ).exists():
            return Response(
                {'detail': 'A lead scrape job is already in progress for your organization.'},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        cooldown_cutoff = timezone.now() - timedelta(seconds=self.COOLDOWN_SECONDS)
        if LeadScrapeJob.objects.filter(
            organization=org,
            created_at__gte=cooldown_cutoff,
        ).exists():
            return Response(
                {'detail': 'Please wait 5 minutes between lead scrape jobs.'},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )

        serializer = LeadScrapeCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        job = LeadScrapeJob.objects.create(
            organization=org,
            query=serializer.validated_data['query'],
            limit=serializer.validated_data['limit'],
            sources=serializer.validated_data.get('sources') or ['yellowpages', 'web_search'],
        )
        scrape_leads_task.delay(str(job.id))
        return Response(LeadScrapeJobSerializer(job).data, status=status.HTTP_202_ACCEPTED)


class LeadScrapeStatusView(APIView):
    """GET /api/v1/leads/scrape/<job_id>/status/ — Poll scrape job progress."""

    def get(self, request, job_id):
        from django.shortcuts import get_object_or_404
        from .models import LeadScrapeJob
        from .serializers import LeadScrapeJobSerializer

        job = get_object_or_404(
            LeadScrapeJob,
            id=job_id,
            organization=request.user.organization,
        )
        return Response(LeadScrapeJobSerializer(job).data, status=status.HTTP_200_OK)


class LeadScrapeHistoryView(APIView):
    """GET /api/v1/leads/scrape/history/ — List past scrape jobs for the organization."""

    def get(self, request):
        from .models import LeadScrapeJob
        from .serializers import LeadScrapeJobSerializer

        jobs = LeadScrapeJob.objects.filter(organization=request.user.organization)[:50]
        return Response(LeadScrapeJobSerializer(jobs, many=True).data, status=status.HTTP_200_OK)
