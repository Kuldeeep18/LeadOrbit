from django.contrib import admin
from django.http import JsonResponse
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView
from rest_framework_simplejwt.views import TokenObtainPairView as BaseTokenObtainPairView
from users.jwt import CustomTokenObtainSerializer

class CustomTokenObtainPairView(BaseTokenObtainPairView):
    serializer_class = CustomTokenObtainSerializer

from users.views import AuthViewSet
from leads.views import (
    BlockedDomainViewSet,
    LeadImportJobViewSet,
    LeadScrapeHistoryView,
    LeadScrapeStartView,
    LeadScrapeStatusView,
    LeadViewSet,
    TagViewSet,
)


from campaigns.views import (
    CampaignViewSet,
    SequenceStepViewSet,
    EmailTemplateViewSet,
    WebhookView,
    DashboardAnalyticsView,
    CronTickView,
    unsubscribe_view,
    ClickTrackingView
)
from campaigns.google_auth_views import (
    GoogleOAuthStartView,
    GoogleOAuthLoginView,
    GoogleOAuthCallbackView,
    ConnectedAccountsListView,
    ConnectedAccountDetailView,
)
from campaigns.views import ConnectedAccountTestConnectionView, OpenTrackingView


def api_root(_request):
    return JsonResponse({
        'status': 'ok',
        'service': 'LeadOrbit backend API',
        'base_path': '/api/v1/',
    })

router = DefaultRouter()
router.register(r'auth', AuthViewSet, basename='auth')
router.register(r'leads', LeadViewSet, basename='leads')
router.register(r'lead-import-jobs', LeadImportJobViewSet, basename='lead-import-jobs')
router.register(r'tags', TagViewSet, basename='tags')
router.register(r'blocked-domains', BlockedDomainViewSet, basename='blocked-domains')
router.register(r'campaigns', CampaignViewSet, basename='campaigns')
router.register(r'email-templates', EmailTemplateViewSet, basename='email-templates')

urlpatterns = [
    path('', api_root, name='api_root'),
    path('admin/', admin.site.urls),
    path('api/v1/token/', CustomTokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('api/v1/token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('api/v1/webhooks/email/', WebhookView.as_view(), name='email_webhook'),
    path('api/v1/analytics/dashboard/', DashboardAnalyticsView.as_view(), name='dashboard_analytics'),
    path('api/v1/cron/tick/', CronTickView.as_view(), name='cron_tick'),
    path('api/v1/leads/scrape/', LeadScrapeStartView.as_view(), name='lead_scrape_start'),
    path('api/v1/leads/scrape/history/', LeadScrapeHistoryView.as_view(), name='lead_scrape_history'),
    path('api/v1/leads/scrape/<uuid:job_id>/status/', LeadScrapeStatusView.as_view(), name='lead_scrape_status'),
    
    
    path('api/v1/clicks/track/', ClickTrackingView.as_view(), name='click-tracking'),
    path('api/v1/opens/track/', OpenTrackingView.as_view(), name='open-tracking'),

    # Google OAuth
    path('api/v1/auth/google/start/', GoogleOAuthStartView.as_view(), name='google_oauth_start'),
    path('api/v1/auth/google/login', GoogleOAuthLoginView.as_view(), name='google_oauth_login'),
    path('api/v1/auth/google/callback', GoogleOAuthCallbackView.as_view(), name='google_oauth_callback'),
    path('auth/google/login', GoogleOAuthLoginView.as_view(), name='google_oauth_login_fallback'),
    path('auth/google/callback', GoogleOAuthCallbackView.as_view(), name='google_oauth_callback_fallback'),
    path('api/v1/connected-accounts/', ConnectedAccountsListView.as_view(), name='connected_accounts'),
    path('api/v1/connected-accounts/test-connection/', ConnectedAccountTestConnectionView.as_view(), name='connected_account_test_connection'),
    path('api/v1/connected-accounts/<uuid:account_id>/', ConnectedAccountDetailView.as_view(), name='connected_account_detail'),
    path('api/v1/unsubscribe/<uuid:lead_id>/<str:token>/', unsubscribe_view, name='unsubscribe'),
    path('api/v1/', include(router.urls)),
]
