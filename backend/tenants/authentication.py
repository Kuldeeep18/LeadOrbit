from rest_framework_simplejwt.authentication import JWTAuthentication
from tenants.middleware import set_current_tenant


class TenantJWTAuthentication(JWTAuthentication):
    """Establish tenant context from the verified user, never token claims."""
    def authenticate(self, request):
        result = super().authenticate(request)
        if result is not None:
            user, _ = result
            set_current_tenant(user.organization)
        return result
