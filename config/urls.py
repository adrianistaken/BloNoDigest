from django.contrib import admin
from django.urls import include, path

from curator import dashboard_views, views

dashboard_patterns = (
    [
        path("", dashboard_views.home, name="home"),
        path("sources/", dashboard_views.sources, name="sources"),
        path("sources/<int:source_id>/run/", dashboard_views.run_source_import, name="run_source_import"),
        path("import-runs/", dashboard_views.import_runs, name="import_runs"),
        path("events/", dashboard_views.events, name="events"),
        path("events/new/", dashboard_views.event_create, name="event_create"),
        path("events/new/quick/", dashboard_views.quick_event_create, name="quick_event_create"),
        path("events/new/quick/choices/", dashboard_views.quick_event_choices, name="quick_event_choices"),
        path("copy-desk/", dashboard_views.copy_desk, name="copy_desk"),
        path("events/<int:event_id>/", dashboard_views.event_detail, name="event_detail"),
        path("events/<int:event_id>/panel/", dashboard_views.event_review_panel, name="event_review_panel"),
        path("events/<int:event_id>/action/", dashboard_views.event_action, name="event_action"),
        path("ai/quick-event/", dashboard_views.quick_event_draft, name="quick_event_draft"),
        path("ai/shorten-description/", dashboard_views.shorten_description, name="shorten_description"),
        path("digests/", dashboard_views.digests, name="digests"),
        path("digests/<int:issue_id>/", dashboard_views.digest_detail, name="digest_detail"),
        path("digests/<int:issue_id>/preview/", dashboard_views.digest_preview, name="digest_preview"),
        path("subscribers/", dashboard_views.subscribers, name="subscribers"),
        path("subscribers/bulk-status/", dashboard_views.bulk_subscriber_status, name="bulk_subscriber_status"),
        path("subscribers/<int:subscriber_id>/status/", dashboard_views.subscriber_status, name="subscriber_status"),
        path("previews/", dashboard_views.previews, name="previews"),
        path("previews/<slug:page>/", dashboard_views.page_preview, name="page_preview"),
    ],
    "dashboard",
)

urlpatterns = [
    path("", views.landing, name="landing"),
    path("thanks/", views.thanks, name="thanks"),
    path("check-email/", views.check_email, name="check_email"),
    path("confirm/<str:token>/", views.confirm_subscription, name="confirm_subscription"),
    path("unsubscribe/<str:token>/", views.unsubscribe, name="unsubscribe"),
    path("issues/", views.issue_archive, name="issue_archive"),
    path("issues/<str:issue_date>/", views.issue_page, name="issue_page"),
    path("preview/latest/", views.preview_latest, name="preview_latest"),
    path("health/", views.health, name="health"),
    path("admin-dashboard/", include(dashboard_patterns)),
    path("django-admin/", admin.site.urls),
]
