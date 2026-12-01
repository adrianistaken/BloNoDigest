"""Small pieces of staff dashboard context shared by every screen."""

from django.conf import settings

from .models import Subscriber


def dashboard_chrome(request):
    if not request.path.startswith("/admin-dashboard/") or not request.user.is_staff:
        return {}
    return {
        "dashboard_active_subscribers": Subscriber.objects.filter(
            region__slug=settings.DEFAULT_REGION_SLUG,
            status=Subscriber.Status.ACTIVE,
        ).count(),
    }
