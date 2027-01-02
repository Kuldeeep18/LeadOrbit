import csv
import json
import os
import re
import uuid

from django.db import transaction
from django.db.models import CharField, Q, Value
from django.db.models.functions import Coalesce, Concat
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import viewsets, parsers, status
from rest_framework.views import APIView
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from tenants.models import Organization
from tenants.throttles import TenantAIThrottle, TenantRateThrottle
from users.permissions import IsEmailVerified, IsOrgManager
from .csv_mapping import STANDARD_FIELD_ALIASES, has_data_rows, read_headers, suggest_fields, validate_fields
from .models import BlockedDomain, Lead, LeadImportJob, Tag, LeadTag
from .serializers import BlockedDomainSerializer, LeadImportJobSerializer, LeadSerializer, TagSerializer


MAX_CSV_IMPORT_BYTES = 10 * 1024 * 1024
MAX_IMPORT_FILENAME_LENGTH = 255
DEFAULT_IMPORT_FILENAME = 'lead-import.csv'
LEAD_ORDERING_FIELDS = frozenset({'created_at', 'score', 'email', 'first_name', 'company'})
VALID_LEAD_STATUS_FILTERS = frozenset({'active', 'unsubscribed'})
CSV_FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r')


def _normalize_import_filename(raw_name):
    """Strip directory components and bound length to LeadImportJob.filename max_length."""
    text = str(raw_name or '').replace('\\', '/').strip()
    base = os.path.basename(text).strip()
    if not base:
        return DEFAULT_IMPORT_FILENAME
    return base[:MAX_IMPORT_FILENAME_LENGTH]


def _export_filename(raw_name):
    """Build a bounded ASCII filename safe for a quoted HTTP header."""
    stem = re.sub(r'[^A-Za-z0-9 _-]', '', str(raw_name or ''))
    stem = stem.strip(' _-')[:120].rstrip(' _-')
    if not stem:
        timestamp = timezone.now().strftime('%Y%m%d_%H%M%S')
        return f'leads_export_{timestamp}.csv'
    return f'{stem}_leads.csv'


def sanitize_csv_cell(value):
    """Neutralize spreadsheet formula-injection payloads without mutating stored data."""
    if value is None:
        return ''
    text = str(value)
    if text.startswith(CSV_FORMULA_PREFIXES):
        return f"'{text}"
    return text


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
        'preview_csv',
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
          ?search=<text>            — filter by name / email / company / tag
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
        elif status_param:
            raise ValidationError(
                {'status': f"Invalid status filter '{status_param}'. Must be 'active' or 'unsubscribed'."}
            )

        # ── Text search ──────────────────────────────────────────────────────
        search = params.get('search', '').strip()
        if search:
            qs = qs.annotate(
                _search_text=Concat(
                    Coalesce('first_name', Value('')),
                    Value(' '),
                    Coalesce('last_name', Value('')),
                    Value(' '),
                    Coalesce('email', Value('')),
                    Value(' '),
                    Coalesce('company', Value('')),
                    output_field=CharField(),
                )
            ).filter(
                Q(_search_text__icontains=search)
                | Q(lead_tags__tag__name__icontains=search)
            )

        ordering = (params.get('ordering') or '').strip()
        if ordering:
            field = ordering[1:] if ordering.startswith('-') else ordering
            if field not in LEAD_ORDERING_FIELDS:
                raise ValidationError({'ordering': 'Unsupported ordering field.'})
            qs = qs.order_by(ordering, 'pk')
        else:
            qs = qs.order_by('-created_at', 'pk')

        return qs.distinct()

    def perform_create(self, serializer):
        serializer.save(organization=self.request.user.organization)

    @action(detail=False, methods=['get'], url_path='export-csv')
    def export_csv(self, request):
        leads = self.filter_queryset(self.get_queryset())

        response = HttpResponse(content_type='text/csv; charset=utf-8')
        filename = _export_filename(request.user.organization.name)
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        writer = csv.writer(response)
        headers = [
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
        writer.writerow([sanitize_csv_cell(header) for header in headers])

        for lead in leads:
            tags = ', '.join(
                lead_tag.tag.name for lead_tag in lead.lead_tags.all()
            )
            status_label = 'Unsubscribed' if lead.global_unsubscribe else 'Active'
            created_at = lead.created_at.isoformat() if lead.created_at else ''
            row = [
                lead.email,
                lead.first_name,
                lead.last_name,
                lead.company,
                lead.phone,
                lead.linkedin_url,
                lead.score,
                status_label,
                tags,
                created_at,
            ]
            writer.writerow([sanitize_csv_cell(cell) for cell in row])

        return response

    @action(detail=False, methods=['delete'], url_path='delete-all')
    def delete_all(self, request):
        _, deleted = Lead.objects.filter(organization=request.user.organization).delete()
        deleted_count = deleted.get(Lead._meta.label, 0)
        return Response(
            {"message": f"Successfully deleted {deleted_count} leads."},
            status=status.HTTP_200_OK,
        )

    @staticmethod
    def _csv_upload(request):
        file_obj = request.FILES.get('file')
        if file_obj is None:
            raise ValueError('No file provided')
        if file_obj.size > MAX_CSV_IMPORT_BYTES:
            raise ValueError(f'CSV file is too large (max {MAX_CSV_IMPORT_BYTES // (1024 * 1024)} MB).')
        return file_obj, _decode_csv_upload(file_obj.read())

    @action(detail=False, methods=['post'], parser_classes=[parsers.MultiPartParser])
    def preview_csv(self, request):
        try:
            _, contents = self._csv_upload(request)
            headers = read_headers(contents)
        except csv.Error:
            return Response({'error': 'Could not read the CSV header.'}, status=status.HTTP_400_BAD_REQUEST)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            'headers': headers,
            'suggestions': suggest_fields(headers),
            'fields': list(STANDARD_FIELD_ALIASES),
        })

    @action(detail=False, methods=['post'], parser_classes=[parsers.MultiPartParser])
    def import_csv(self, request):
        task_kwargs = {}
        try:
            file_obj, file_contents = self._csv_upload(request)
            headers = read_headers(file_contents)
            if not has_data_rows(file_contents):
                raise ValueError('The CSV has no data rows to import.')
            if 'mapping' in request.data:
                raw_mapping = request.data['mapping']
                if not isinstance(raw_mapping, str):
                    raise ValueError('Provide a JSON column mapping.')
                mapping = json.loads(raw_mapping)
                if not isinstance(mapping, dict):
                    raise ValueError('Provide a JSON object column mapping.')
                task_kwargs['column_mapping'] = validate_fields(headers, mapping)
        except (csv.Error, json.JSONDecodeError):
            return Response({'error': 'Could not read the CSV header or mapping.'}, status=status.HTTP_400_BAD_REQUEST)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        safe_filename = _normalize_import_filename(getattr(file_obj, 'name', ''))
        job = LeadImportJob.objects.create(
            organization=request.user.organization,
            filename=safe_filename,
        )
        # Trigger async celery task
        from .tasks import import_leads_from_csv
        import_leads_from_csv.delay(file_contents, str(request.user.organization_id), str(job.id), **task_kwargs)

        return Response(
            {
                "message": "File received. Processing in background.",
                "filename": safe_filename,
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
    manager_actions = frozenset({'create', 'update', 'partial_update', 'destroy'})

    def get_permissions(self):
        permissions = super().get_permissions()
        if self.action in self.manager_actions:
            permissions.append(IsOrgManager())
        return permissions

    def get_queryset(self):
        return BlockedDomain.objects.filter(organization=self.request.user.organization)

    def perform_create(self, serializer):
        serializer.save(organization=self.request.user.organization)


class LeadScrapeStartView(APIView):
    """POST /api/v1/leads/scrape/ — Start an AI browser lead-scraping job."""

    permission_classes = (IsAuthenticated, IsEmailVerified, IsOrgManager)
    throttle_classes = (TenantRateThrottle, TenantAIThrottle)
    COOLDOWN_SECONDS = 300  # 5 minutes between scrape jobs per organization

    def post(self, request):
        from datetime import timedelta
        from django.utils import timezone
        from .models import LeadScrapeJob
        from .serializers import LeadScrapeCreateSerializer, LeadScrapeJobSerializer
        from .tasks import ScrapeConfigurationError, require_scrape_gemini_key, scrape_leads_task

        # Read the request body before taking the lock; a slow client must not hold it.
        serializer = LeadScrapeCreateSerializer(data=request.data)

        with transaction.atomic():
            # Serialize scrape starts per organization so concurrent requests cannot
            # both pass the active-job and cooldown checks before a job exists.
            org = get_object_or_404(
                Organization.objects.select_for_update(),
                pk=request.user.organization_id,
            )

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

            serializer.is_valid(raise_exception=True)

            try:
                require_scrape_gemini_key(org)
            except ScrapeConfigurationError as exc:
                return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

            job = LeadScrapeJob.objects.create(
                organization=org,
                query=serializer.validated_data['query'],
                limit=serializer.validated_data['limit'],
                sources=serializer.validated_data.get('sources') or ['yellowpages', 'web_search'],
            )

        # Queue only after the commit, so the worker can always load the job.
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
