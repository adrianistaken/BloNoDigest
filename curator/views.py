"""Public views: landing, signup, thanks, unsubscribe, health, issue archive."""

import logging
from datetime import datetime, timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_http_methods

from .emails import render_digest, send_confirmation_email
from .forms import SignupForm
from .models import DigestIssue, Region, Subscriber, make_token

logger = logging.getLogger("curator.views")

SIGNUP_RATE_LIMIT = 10  # per IP per hour
CONFIRMATION_LIFETIME = timedelta(hours=48)
RESEND_DELAY = timedelta(minutes=5)


def _client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR", "")


@transaction.atomic
def _request_confirmation(email, source):
    region = Region.objects.get(slug=settings.DEFAULT_REGION_SLUG)
    subscriber, created = Subscriber.objects.select_for_update().get_or_create(
        region=region, email=email,
        defaults={"status": Subscriber.Status.PENDING, "source": source},
    )
    if not created:
        if subscriber.status not in (Subscriber.Status.PENDING, Subscriber.Status.UNSUBSCRIBED):
            return
        now = timezone.now()
        if subscriber.status == Subscriber.Status.PENDING and now - subscriber.subscribed_at < RESEND_DELAY:
            return
        subscriber.status = Subscriber.Status.PENDING
        subscriber.subscribed_at = now
        subscriber.source = source
        subscriber.confirmation_token = make_token()
        subscriber.save(update_fields=[
            "status", "subscribed_at", "source", "confirmation_token", "updated_at",
        ])
    transaction.on_commit(lambda: send_confirmation_email(subscriber))


@require_http_methods(["GET", "POST"])
def landing(request):
    form = SignupForm(request.POST) if request.method == "POST" else SignupForm()

    if request.method == "POST" and form.is_valid():
        if form.cleaned_data["website"]:
            return redirect("check_email")  # honeypot hit: pretend success, store nothing

        ip_key = f"signup-rate:{_client_ip(request)}"
        attempts = cache.get(ip_key, 0)
        if attempts >= SIGNUP_RATE_LIMIT:
            form.add_error("email", "Too many signups from your network. Try again later.")
        elif form.verify_turnstile():
            cache.set(ip_key, attempts + 1, 3600)
            email = form.cleaned_data["email"].lower().strip()
            _request_confirmation(email, form.cleaned_data["source"])
            return redirect("check_email")

    return render(request, "curator/landing.html", {
        "form": form, "turnstile_site_key": settings.TURNSTILE_SITE_KEY,
    })


def check_email(request):
    return render(request, "curator/check_email.html")


@never_cache
@require_http_methods(["GET", "POST"])
def confirm_subscription(request, token):
    preview = token == "test-token"
    now = timezone.now()
    pending = Subscriber.objects.filter(
        confirmation_token=token,
        status=Subscriber.Status.PENDING,
        subscribed_at__gte=now - CONFIRMATION_LIFETIME,
    )
    # A GET never activates a subscriber, including email previews and prefetches.
    if request.method == "POST":
        if preview:
            return redirect("thanks")
        # Keep unsubscribe links in previously delivered digests usable after re-signup.
        if pending.update(
            status=Subscriber.Status.ACTIVE, subscribed_at=now, unsubscribed_at=None,
            confirmation_token=make_token(), updated_at=now,
        ):
            return redirect("thanks")
    # Browsers send Sec-Fetch-User for a navigation initiated by a user gesture.
    # When the signal is missing, the reader can still submit the form manually.
    clicked = (
        request.method == "GET"
        and request.headers.get("Sec-Fetch-User") == "?1"
        and request.headers.get("Sec-Fetch-Mode") == "navigate"
        and request.headers.get("Sec-Fetch-Dest") == "document"
    )
    response = render(request, "curator/confirm.html", {
        "preview": preview, "valid": preview or pending.exists(), "clicked": clicked,
    })
    # Keep the token out of third-party requests while preserving Django's CSRF checks.
    response["Referrer-Policy"] = "same-origin"
    return response


def thanks(request):
    latest = DigestIssue.objects.filter(status=DigestIssue.Status.SENT).order_by(
        "-target_start_date", "-sent_at"
    ).first()
    return render(request, "curator/thanks.html", {"latest": latest})


@csrf_exempt
@require_http_methods(["GET", "POST"])
def unsubscribe(request, token):
    """Mail clients send an RFC 8058 POST without browser cookies or a CSRF token."""
    if request.method == "POST" and request.POST.get("List-Unsubscribe") == "One-Click":
        subscriber = get_object_or_404(Subscriber, unsubscribe_token=token)
        if subscriber.status == Subscriber.Status.ACTIVE:
            subscriber.unsubscribe()
        return HttpResponse()
    return _unsubscribe_confirmation(request, token)


@csrf_protect
def _unsubscribe_confirmation(request, token):
    """A link preview only shows the confirmation page."""
    if token == "test-token":
        return render(request, "curator/unsubscribe.html", {"is_test": True})
    subscriber = Subscriber.objects.filter(unsubscribe_token=token).first()
    if subscriber is None:
        response = render(request, "curator/unsubscribe.html", {"invalid_link": True}, status=404)
        response["Referrer-Policy"] = "no-referrer"
        return response
    just_unsubscribed = False
    if request.method == "POST" and subscriber.status == Subscriber.Status.ACTIVE:
        subscriber.unsubscribe()
        just_unsubscribed = True
    return render(
        request,
        "curator/unsubscribe.html",
        {"subscriber": subscriber, "just_unsubscribed": just_unsubscribed},
    )


def issue_archive(request):
    """Public list of every sent issue, newest first."""
    issues = (
        DigestIssue.objects.filter(status=DigestIssue.Status.SENT)
        .annotate(event_count=Count("digest_events", filter=Q(digest_events__include_in_email=True)))
        .order_by("-target_start_date", "-sent_at")
    )
    return render(request, "curator/issues.html", {"issues": issues})


def issue_page(request, issue_date):
    """Public web version of one issue (also the email's view-in-browser target)."""
    try:
        start = datetime.strptime(issue_date, "%Y-%m-%d").date()
    except ValueError:
        raise Http404
    issues = DigestIssue.objects.filter(target_start_date=start)
    issue = issues.filter(status=DigestIssue.Status.SENT).order_by("-sent_at").first()
    if issue is None and request.user.is_staff:  # staff can proof drafts at the real URL
        issue = issues.order_by("-id").first()
    if issue is None:
        raise Http404
    # Sent issues serve their frozen snapshot; drafts (and legacy issues sent
    # before snapshots existed) render live in the current design.
    if issue.status == DigestIssue.Status.SENT and issue.rendered_html:
        return HttpResponse(issue.rendered_html)
    html, _ = render_digest(issue, unsubscribe_url="", web_version=True)
    return HttpResponse(html)


def preview_latest(request):
    """Legacy hidden preview URL — now just points at the newest public issue."""
    issue = (
        DigestIssue.objects.filter(status=DigestIssue.Status.SENT)
        .order_by("-target_start_date", "-sent_at")
        .first()
    )
    if issue is None and request.user.is_staff:
        issue = DigestIssue.objects.first()
    if issue is None:
        raise Http404
    return redirect(issue.public_path)


def health(request):
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    return JsonResponse({"status": "ok"})
