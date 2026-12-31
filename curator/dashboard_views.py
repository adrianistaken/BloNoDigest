"""Internal review dashboard (spec §19/§23). Staff-only, utilitarian."""

import base64
import csv
import logging
from datetime import datetime, time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.db import transaction
from django.forms.utils import from_current_timezone
from django.db.models import Count, Prefetch, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST

from .ai import AIShorteningError, shorten_event_description, draft_quick_event
from .automations import get_automations
from .digests import draft_event_changes, duplicate_digest_issue, generate_digest_issue, issue_coverage_start, sync_digest_issue, sync_issue_date_copy, thursday_events_for_issue, upcoming_weekend
from .emails import confirmation_message, failed_digest_subscribers, retry_failed_digest, email_layout, featured_pick, render_digest, send_digest, send_test_email, send_test_confirmation_email
from .forms import EventCopyForm, EventForm, ManualEventForm, QuickEventDraftForm, QuickEventForm, ReviewEventCopyForm, SignupForm
from .ingest.dedupe import duplicate_group_key
from .ingest.score import score_event
from .ingest.importer import import_source
from .models import (
    DigestEvent,
    DigestSection,
    SectionPreset,
    DigestIssue,
    Event,
    EventSource,
    ImportRun,
    Region,
    Subscriber,
    make_token,
)
from .time_formatting import normalize_event_time

logger = logging.getLogger(__name__)


def _default_region():
    return Region.objects.get(slug=settings.DEFAULT_REGION_SLUG)


@staff_member_required
def home(request):
    return redirect("dashboard:events")


@staff_member_required
def sources(request):
    region = _default_region()
    source_list = (
        region.sources.all()
        .annotate(event_count=Count("primary_events", distinct=True))
        .prefetch_related(
            Prefetch(
                "import_runs",
                queryset=ImportRun.objects.order_by("-started_at")[:3],
                to_attr="recent_runs",
            )
        )
        .order_by("name")
    )
    for source in source_list:
        source.last_run = source.recent_runs[0] if source.recent_runs else None
        source.recovered_after_failure = bool(
            source.last_run
            and source.last_run.status in (ImportRun.Status.SUCCESS, ImportRun.Status.PARTIAL_SUCCESS)
            and any(run.status == ImportRun.Status.FAILED for run in source.recent_runs[1:])
        )
    automations = get_automations()
    last_run = ImportRun.objects.filter(source__region=region).first()
    for automation in automations:
        automation["last_evidence"] = last_run.started_at if "import" in automation["file"] and last_run else None
    return render(request, "dashboard/sources.html", {"sources": source_list, "region": region, "automations": automations})


@staff_member_required
@require_POST
def run_source_import(request, source_id):
    source = get_object_or_404(EventSource, pk=source_id)
    run = import_source(source, trigger=ImportRun.Trigger.MANUAL)
    level = messages.SUCCESS if run.status in ("success", "partial_success") else messages.ERROR
    messages.add_message(
        request, level,
        f"{source.name}: {run.status} — found {run.events_found_count}, "
        f"created {run.events_created_count}, updated {run.events_updated_count}, "
        f"rejected {run.events_rejected_count}."
        + (f" Error: {run.error_message[:200]}" if run.error_message else ""),
    )
    return redirect("dashboard:sources")


@staff_member_required
def import_runs(request):
    runs = ImportRun.objects.select_related("source").all()[:100]
    return render(request, "dashboard/import_runs.html", {"runs": runs})


@staff_member_required
def events(request):
    region = _default_region()
    queryset = region.events.select_related("primary_source", "duplicate_of").all()
    focused_event_id = request.GET.get("event", "")

    status = request.GET.get("status", Event.Status.NEEDS_REVIEW)
    if status:
        queryset = queryset.filter(status=status)

    quick = request.GET.get("filter", "this_weekend")
    today = timezone.now().date()
    friday, sunday = upcoming_weekend(region.timezone)
    if quick == "this_weekend":
        queryset = queryset.filter(starts_at__date__gte=friday, starts_at__date__lte=sunday)
    elif quick == "next_week":
        queryset = queryset.filter(
            starts_at__date__gt=sunday, starts_at__date__lte=sunday + timedelta(days=7)
        )
    elif quick == "upcoming":
        queryset = queryset.filter(starts_at__date__gte=today)
    elif quick == "duplicates":
        queryset = queryset.filter(Q(duplicate_of__isnull=False) | Q(duplicates__isnull=False)).distinct()
    elif quick == "missing_location":
        queryset = queryset.filter(venue_name="", city="", address_line="")
    elif quick == "missing_time":
        queryset = queryset.filter(time_is_known=False)

    query = request.GET.get("q", "").strip()
    if query:
        queryset = queryset.filter(
            Q(canonical_title__icontains=query)
            | Q(venue_name__icontains=query)
            | Q(description__icontains=query)
            | Q(primary_source__name__icontains=query)
        )

    source_slug = request.GET.get("source", "")
    if source_slug:
        queryset = queryset.filter(primary_source__slug=source_slug)

    if focused_event_id.isdigit():
        queryset = region.events.select_related("primary_source", "duplicate_of").filter(pk=focused_event_id)
        status = quick = source_slug = query = ""

    # Column sorting: ?sort=<key>&dir=asc|desc, whitelisted to real fields
    sortable = {
        "title": "canonical_title",
        "when": "starts_at",
        "where": "city",
        "source": "primary_source__name",
        "score": "quality_score",
        "status": "status",
    }
    sort = request.GET.get("sort", "when")
    if sort not in sortable:
        sort = "when"
    direction = "desc" if request.GET.get("dir") == "desc" else "asc"
    order = sortable[sort] if direction == "asc" else f"-{sortable[sort]}"
    queryset = queryset.order_by(order, "starts_at")

    # Prebuilt header links that preserve filters and flip direction on re-click
    base_params = {"status": status, "filter": quick, "source": source_slug, "q": query}
    # Preserve explicit empty values so sorting keeps "all" / "none" selected.
    filter_query = urlencode(base_params)
    sort_columns = {}
    for key in sortable:
        next_dir = "desc" if (sort == key and direction == "asc") else "asc"
        sort_query = f"sort={key}&dir={next_dir}"
        sort_columns[key] = {
            "url": f"?{filter_query}&{sort_query}" if filter_query else f"?{sort_query}",
            "arrow": ("▲" if direction == "asc" else "▼") if sort == key else "",
        }

    page = Paginator(queryset, 50).get_page(request.GET.get("page"))
    requested_event = request.GET.get("selected", "")
    selected = next((event for event in page if str(event.pk) == requested_event), None)
    if selected is None:
        selected = next(iter(page), None)
    context = {
        "page": page,
        "result_count": page.paginator.count,
        "sort_columns": sort_columns,
        "statuses": Event.Status.choices,
        "current": {"status": status, "filter": quick, "source": source_slug, "q": query},
        "focused_event": bool(focused_event_id.isdigit()),
        "selected_event": selected,
        "selected_copy_form": ReviewEventCopyForm(instance=selected, prefix=f"event-{selected.pk}") if selected else None,
    }
    return render(request, "dashboard/events.html", context)


@staff_member_required
@require_GET
def event_review_panel(request, event_id):
    region = _default_region()
    event = get_object_or_404(
        region.events.select_related("primary_source", "duplicate_of"), pk=event_id
    )
    return render(request, "dashboard/_event_review_panel.html", {
        "event": event,
        "copy_form": ReviewEventCopyForm(instance=event, prefix=f"event-{event.pk}"),
    })


@staff_member_required
def copy_desk(request):
    """Keep old Copy desk links and form posts working after consolidation."""
    region = _default_region()

    if request.method == "POST":
        event = get_object_or_404(Event, pk=request.POST.get("event_id"), region=region)
        form = EventCopyForm(request.POST, instance=event, prefix=f"event-{event.pk}")
        if form.is_valid():
            event = form.save(commit=False)
            if not event.description.strip():
                event.description = event.editorial_description
            event.save()
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"saved": True, "has_editorial_copy": event.has_editorial_copy,
                                     "editorial_time": event.editorial_time})
        elif request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"errors": form.errors.get_json_data()}, status=400)
        return redirect(f"{reverse('dashboard:events')}?event={event.pk}")

    event_id = request.GET.get("event", "")
    if event_id.isdigit():
        return redirect(f"{reverse('dashboard:events')}?event={event_id}")
    return redirect(f"{reverse('dashboard:events')}?status=approved&filter=this_weekend")


@staff_member_required
def event_create(request):
    region = _default_region()
    with timezone.override(ZoneInfo(region.timezone)):
        form = ManualEventForm(request.POST if request.method == "POST" else None)
        if request.method == "POST" and form.is_valid():
            event = form.save(commit=False)
            event.region = region
            event.timezone = region.timezone
            event.approved_for_digest = event.status == Event.Status.APPROVED
            event.quality_score = score_event(event)
            event.duplicate_group_key = duplicate_group_key(event.canonical_title, event.starts_at)
            event.save()
            messages.success(request, "Manual event created.")
            return redirect("dashboard:event_detail", event_id=event.pk)
        return render(request, "dashboard/event_create.html", {"form": form, "region": region})


@staff_member_required
@require_GET
def quick_event_choices(request):
    """Read-only, region-scoped source events for the quick event picker."""
    region = _default_region()
    with timezone.override(ZoneInfo(region.timezone)):
        events = region.events.all()
        week = request.GET.get("week", "")
        status = request.GET.get("status", "")
        query = request.GET.get("q", "").strip()
        if week:
            try:
                day = datetime.strptime(week, "%Y-%m-%d").date()
                monday = day - timedelta(days=day.weekday())
                end = monday + timedelta(days=7)
                start_at = from_current_timezone(datetime.combine(monday, time.min))
                end_at = from_current_timezone(datetime.combine(end, time.min))
            except (ValueError, OverflowError):
                return JsonResponse({"error": "Choose a valid date within the week."}, status=400)
            events = events.filter(starts_at__gte=start_at, starts_at__lt=end_at)
        if status == "approved":
            events = events.filter(status=Event.Status.APPROVED)
        elif status == "not_approved":
            events = events.exclude(status=Event.Status.APPROVED)
        elif status:
            return JsonResponse({"error": "Choose a valid approval status."}, status=400)
        if query:
            events = events.filter(Q(canonical_title__icontains=query) | Q(editorial_title__icontains=query))
        page = Paginator(events.order_by("-created_at", "-pk"), 20).get_page(request.GET.get("page"))
        results = []
        for event in page:
            copy = DigestEvent(event=event)
            fields = {
                "start_date": timezone.localdate(event.starts_at).isoformat(),
                "editorial_title": event.editorial_title or event.canonical_title,
                "editorial_time": normalize_event_time(event.editorial_time) or copy.display_time,
                "editorial_location": copy.display_location,
                "editorial_price": event.editorial_price or copy.display_price,
                "source_url": event.source_url,
                "editorial_description": copy.blurb,
            }
            results.append({"id": event.pk, "status": event.get_status_display(), "fields": fields})
        return JsonResponse({"events": results, "page": page.number,
                             "pages": page.paginator.num_pages, "count": page.paginator.count})


@staff_member_required
def quick_event_create(request):
    region = _default_region()
    with timezone.override(ZoneInfo(region.timezone)):
        form = QuickEventForm(request.POST if request.method == "POST" else None)
        if request.method == "POST" and form.is_valid():
            event = form.save(commit=False)
            event.region = region
            event.timezone = region.timezone
            event.canonical_title = event.editorial_title
            event.description = event.editorial_description
            event.venue_name = event.editorial_location
            event.price_text = event.editorial_price
            event.starts_at = from_current_timezone(datetime.combine(form.cleaned_data["start_date"], time.min))
            event.time_is_known = False
            event.status = Event.Status.APPROVED
            event.approved_for_digest = True
            event.quality_score = score_event(event)
            event.duplicate_group_key = duplicate_group_key(event.canonical_title, event.starts_at)
            event.save()
            messages.success(request, "Quick event created.")
            if request.POST.get("after_create") == "another":
                return redirect("dashboard:quick_event_create")
            return redirect("dashboard:event_detail", event_id=event.pk)
        return render(request, "dashboard/quick_event_create.html", {"form": form, "region": region})


@staff_member_required
def event_detail(request, event_id):
    event = get_object_or_404(
        Event.objects.select_related("primary_source", "duplicate_of"), pk=event_id
    )
    if request.method == "POST":
        form = EventForm(request.POST, instance=event)
        if form.is_valid():
            updated = form.save(commit=False)
            updated.approved_for_digest = updated.status == Event.Status.APPROVED
            updated.save()
            messages.success(request, "Event saved.")
            return redirect("dashboard:event_detail", event_id=event.pk)
    else:
        form = EventForm(instance=event)

    possible_duplicates = (
        Event.objects.filter(region=event.region, duplicate_group_key=event.duplicate_group_key)
        .exclude(pk=event.pk)
        if event.duplicate_group_key else Event.objects.none()
    )
    context = {
        "event": event,
        "form": form,
        "possible_duplicates": list(possible_duplicates) + list(event.duplicates.all()),
        "source_links": event.source_links.select_related("source"),
    }
    return render(request, "dashboard/event_detail.html", context)


@staff_member_required
@require_POST
def quick_event_draft(request):
    if len(request.FILES.getlist("source_image")) > 1:
        return JsonResponse({"error": "Use one screenshot at a time."}, status=400)
    form = QuickEventDraftForm(request.POST, request.FILES)
    if not form.is_valid():
        return JsonResponse({"error": " ".join(message for errors in form.errors.values() for message in errors)}, status=400)
    source_image = form.cleaned_data["source_image"]
    image_data_url = None
    if source_image is not None:
        encoded_image = base64.b64encode(source_image.read()).decode("ascii")
        image_data_url = f"data:{source_image.content_type};base64,{encoded_image}"
    region = _default_region()
    try:
        result = draft_quick_event(form.cleaned_data["source_text"], image_data_url=image_data_url,
                                  timezone_name=region.timezone,
                                  today=timezone.localdate(timezone=ZoneInfo(region.timezone)).isoformat())
    except AIShorteningError as exc:
        return JsonResponse({"error": str(exc)}, status=503)
    return JsonResponse(result)


@staff_member_required
@require_POST
def shorten_description(request):
    description = request.POST.get("description", "").strip()
    if not description:
        return JsonResponse({"error": "Add a description before shortening it."}, status=400)
    if len(description) > 20_000:
        return JsonResponse(
            {"error": "This description is too long to shorten. Trim it below 20,000 characters."},
            status=400,
        )
    try:
        draft = shorten_event_description(description)
    except AIShorteningError as exc:
        return JsonResponse({"error": str(exc)}, status=503)
    return JsonResponse({"description": draft})


@staff_member_required
@require_POST
def event_action(request, event_id):
    event = get_object_or_404(Event, pk=event_id, region=_default_region())
    action = request.POST.get("action")
    is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    if action in ("approve", "save_copy"):
        if request.POST.get("save_copy") == "1":
            form = ReviewEventCopyForm(request.POST, instance=event, prefix=f"event-{event.pk}")
            if not form.is_valid():
                error = next(iter(form.errors.values()))[0]
                if is_ajax:
                    return JsonResponse({"error": str(error)}, status=400)
                messages.error(request, f"Newsletter copy was not saved: {error}")
                return redirect(request.POST.get("next") or "dashboard:events")
            event = form.save(commit=False)
            if not event.description.strip():
                event.description = event.editorial_description
        elif action == "save_copy":
            return JsonResponse({"error": "Newsletter fields are required."}, status=400) if is_ajax else redirect(request.POST.get("next") or "dashboard:events")
        if action == "approve":
            event.status = Event.Status.APPROVED
            event.approved_for_digest = True
    elif action == "reject":
        event.status = Event.Status.REJECTED
        event.approved_for_digest = False
    elif action == "mark_duplicate":
        event.status = Event.Status.DUPLICATE
        event.approved_for_digest = False
    else:
        if is_ajax:
            return JsonResponse({"error": "Unknown action."}, status=400)
        return redirect(request.POST.get("next") or "dashboard:events")
    if action in ("approve", "save_copy") and request.POST.get("save_copy") == "1":
        event.save()
    else:
        event.save(update_fields=["status", "approved_for_digest", "updated_at"])
    if is_ajax:
        return JsonResponse({"status": event.status, "title": event.canonical_title})
    return redirect(request.POST.get("next") or "dashboard:events")


@staff_member_required
def digests(request):
    region = _default_region()
    if request.method == "POST":
        issue = generate_digest_issue(region.slug)
        messages.success(
            request, f"Draft generated with {issue.digest_events.count()} events."
        )
        return redirect("dashboard:digest_detail", issue_id=issue.pk)
    issues = region.digest_issues.all()
    friday, _ = upcoming_weekend(region.timezone)
    current_draft = issues.filter(status=DigestIssue.Status.DRAFT, target_start_date=friday).order_by("-generated_at").first()
    return render(request, "dashboard/digests.html", {"issues": issues, "current_draft": current_draft})


@staff_member_required
def digest_detail(request, issue_id):
    issue = get_object_or_404(DigestIssue, pk=issue_id)

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add_thursday_events":
            if issue.status != DigestIssue.Status.DRAFT:
                messages.error(request, "Only drafts can have events added.")
            else:
                ids = request.POST.getlist("event_ids")
                if not ids or any(not value.isdigit() for value in ids):
                    messages.error(request, "Select at least one Thursday event.")
                else:
                    selected = list(thursday_events_for_issue(issue).filter(pk__in=ids))
                    if len(selected) != len(set(ids)):
                        messages.error(request, "Some selected events are no longer available for this issue.")
                    else:
                        next_position = issue.digest_events.count()
                        for offset, event in enumerate(selected):
                            issue.digest_events.create(
                                event=event, section="top_picks", position=next_position + offset,
                                manual_include=True,
                            )
                        sync_issue_date_copy(issue)
                        messages.success(request, f"Added {len(selected)} Thursday event{'s' if len(selected) != 1 else ''} to this draft.")
            return redirect("dashboard:digest_detail", issue_id=issue.pk)
        if action == "sync_events":
            if issue.status != DigestIssue.Status.DRAFT:
                messages.error(request, "Only drafts can be updated from events.")
            else:
                added, hidden = sync_digest_issue(issue)
                sync_issue_date_copy(issue)
                messages.success(request, f"Draft updated: {added} added, {hidden} removed from the email.")
            return redirect("dashboard:digest_detail", issue_id=issue.pk)
        if action == "duplicate_issue":
            duplicate = duplicate_digest_issue(issue)
            messages.success(request, "Digest duplicated as a new draft.")
            return redirect("dashboard:digest_detail", issue_id=duplicate.pk)
        if action == "delete_draft":
            if issue.status != DigestIssue.Status.DRAFT:
                messages.error(request, "Only draft digests can be deleted.")
                return redirect("dashboard:digest_detail", issue_id=issue.pk)
            issue.delete()
            messages.success(request, "Draft deleted. Your events are still available.")
            return redirect("dashboard:digests")
        if action in ("set_blurb", "set_placement", "set_featured", "remove", "restore"):
            _digest_event_action(request, issue, action)
            if action in ("remove", "restore") and issue.status == DigestIssue.Status.DRAFT:
                sync_issue_date_copy(issue)
        elif action == "create_section":
            title = request.POST.get("title", "").strip()[:100]
            if title:
                issue.custom_sections.create(title=title, position=issue.custom_sections.count())
                if request.POST.get("save_preset") and not SectionPreset.objects.filter(
                    title__iexact=title
                ).exists():
                    SectionPreset.objects.create(title=title)
        elif action == "rename_section":
            section = get_object_or_404(
                DigestSection, pk=request.POST.get("section_id"), digest_issue=issue
            )
            title = request.POST.get("title", "").strip()
            if not title or len(title) > 100:
                messages.error(request, "Section names must be between 1 and 100 characters.")
                return redirect("dashboard:digest_detail", issue_id=issue.pk)
            section.title = title
            section.save(update_fields=["title"])
        elif action == "set_section_intro":
            section = get_object_or_404(
                DigestSection, pk=request.POST.get("section_id"), digest_issue=issue
            )
            section.intro_text = request.POST.get("intro_text", "").strip()
            section.save(update_fields=["intro_text"])
        elif action == "delete_preset":
            get_object_or_404(SectionPreset, pk=request.POST.get("preset_id")).delete()
        elif action == "delete_section":
            section = get_object_or_404(
                DigestSection, pk=request.POST.get("section_id"), digest_issue=issue
            )
            section.delete()  # events fall back to their day (FK is SET_NULL)
        elif action == "move_section":
            section = get_object_or_404(
                DigestSection, pk=request.POST.get("section_id"), digest_issue=issue
            )
            ordered = list(issue.custom_sections.all())
            index = next(i for i, s in enumerate(ordered) if s.pk == section.pk)
            swap = index - 1 if request.POST.get("direction") == "up" else index + 1
            if 0 <= swap < len(ordered):
                ordered[index], ordered[swap] = ordered[swap], ordered[index]
                for i, s in enumerate(ordered):
                    s.position = i
                DigestSection.objects.bulk_update(ordered, ["position"])
        elif action == "update_meta":
            issue.subject_line = request.POST.get("subject_line", issue.subject_line)[:300]
            issue.intro_text = request.POST.get("intro_text", issue.intro_text)
            issue.media_enabled = request.POST.get("media_enabled") == "on"
            issue.media_url = request.POST.get("media_url", "").strip()[:1000]
            issue.media_alt = request.POST.get("media_alt", "").strip()[:300]
            issue.media_caption = request.POST.get("media_caption", "").strip()[:300]
            issue.media_link = request.POST.get("media_link", "").strip()[:1000]
            if request.POST.get("media_placement") in dict(DigestIssue.MediaPlacement.choices):
                issue.media_placement = request.POST["media_placement"]
            issue.save()
            messages.success(request, "Digest details saved.")
        elif action == "send_test":
            to = send_test_email(issue, request.POST.get("test_email") or None)
            messages.success(request, f"Test email sent to {to}.")
        elif action == "refresh_snapshot":
            if issue.status == DigestIssue.Status.SENT:
                issue.rendered_html, _ = render_digest(issue, unsubscribe_url="", web_version=True)
                issue.save(update_fields=["rendered_html", "updated_at"])
                messages.success(request, "Public page re-rendered in the current design.")
            else:
                messages.error(request, "Only sent issues have a public page snapshot.")
        elif action == "retry_failed":
            if issue.status != DigestIssue.Status.SENT:
                messages.error(request, "Only sent issues can have failed deliveries retried.")
            else:
                sent, failed = retry_failed_digest(issue)
                message = f"Retry complete: {sent} sent, {failed} failed."
                if failed:
                    messages.warning(request, message)
                else:
                    messages.success(request, message)
        elif action == "send_final":
            if issue.status == DigestIssue.Status.SENT:
                messages.error(request, "This issue was already sent.")
            else:
                sent, failed = send_digest(issue)
                messages.success(request, f"Digest sent to {sent} subscribers ({failed} failed).")
        elif action == "send_one":
            email = request.POST.get("recipient_email", "").strip().lower()
            try:
                validate_email(email)
            except ValidationError:
                messages.error(request, "Enter a valid subscriber email address.")
            else:
                subscriber = Subscriber.objects.filter(
                    region=issue.region, email__iexact=email, status=Subscriber.Status.ACTIVE
                ).first()
                if subscriber is None:
                    messages.error(request, "No active subscriber with that email address exists in this region.")
                elif issue.email_sends.filter(subscriber=subscriber, status="sent").exists():
                    messages.error(request, "This subscriber already received this digest.")
                else:
                    sent, failed = send_digest(issue, subscriber=subscriber)
                    if sent:
                        messages.success(request, f"Digest delivered to {subscriber.email}; Last email was updated.")
                    else:
                        messages.error(request, f"Delivery to {subscriber.email} failed; Last email was not updated.")
        return redirect("dashboard:digest_detail", issue_id=issue.pk)

    days, sections = email_layout(issue)
    featured = featured_pick(days, sections)
    # Sections with no visible events are skipped by the email, but the
    # builder must still show them as drop targets — a brand-new section is
    # exactly where you want to drag things.
    rendered_keys = {group["key"] for group in sections}
    empty_sections = [
        cs for cs in issue.custom_sections.all() if f"custom-{cs.pk}" not in rendered_keys
    ]
    # Quick-add chips: hide presets whose title already exists on this issue
    existing_titles = {cs.title.lower() for cs in issue.custom_sections.all()}
    available_presets = [
        p for p in SectionPreset.objects.all() if p.title.lower() not in existing_titles
    ]
    sync_additions, sync_removals = draft_event_changes(issue) if issue.status == DigestIssue.Status.DRAFT else ([], [])
    context = {
        "issue": issue,
        "coverage_start_date": issue_coverage_start(issue),
        "thursday_events": thursday_events_for_issue(issue) if issue.status == DigestIssue.Status.DRAFT else [],
        "thursday_date": issue.target_start_date - timedelta(days=1),
        "sync_additions": sync_additions,
        "sync_removals": sync_removals,
        # Same grouping the email uses, so the builder mirrors what readers see
        "days": days,
        "sections": sections,
        "empty_sections": empty_sections,
        "available_presets": available_presets,
        "custom_sections": issue.custom_sections.all(),
        "featured_pk": featured.pk if featured else None,
        "featured_is_pinned": featured.featured if featured else False,
        "removed": issue.digest_events.filter(include_in_email=False).select_related("event"),
        "failed_subscriber_count": failed_digest_subscribers(issue).count(),
        "active_subscriber_count": issue.region.subscribers.filter(
            status=Subscriber.Status.ACTIVE
        ).count(),
    }
    return render(request, "dashboard/digest_detail.html", context)


def _digest_event_action(request, issue, action):
    digest_event = get_object_or_404(
        DigestEvent, pk=request.POST.get("digest_event_id"), digest_issue=issue
    )
    if action == "set_blurb":
        digest_event.custom_title = request.POST.get("custom_title", "").strip()[:300]
        digest_event.custom_time = request.POST.get("custom_time", "").strip()[:50]
        digest_event.custom_location = request.POST.get("custom_location", "").strip()[:300]
        digest_event.custom_price = request.POST.get("custom_price", "").strip()[:100]
        digest_event.custom_blurb = request.POST.get("custom_blurb", "")
        digest_event.save(
            update_fields=[
                "custom_title", "custom_time", "custom_location", "custom_price", "custom_blurb"
            ]
        )
    elif action == "set_placement":
        section_id = request.POST.get("custom_section_id") or None
        digest_event.custom_section = (
            issue.custom_sections.filter(pk=section_id).first() if section_id else None
        )
        digest_event.save(update_fields=["custom_section"])
    elif action == "set_featured":
        # Toggle the pinned Pick of the Week; only one per issue
        if digest_event.featured:
            digest_event.featured = False
            digest_event.save(update_fields=["featured"])
        else:
            issue.digest_events.update(featured=False)
            digest_event.featured = True
            digest_event.save(update_fields=["featured"])
    elif action == "remove":
        digest_event.include_in_email = False
        digest_event.save(update_fields=["include_in_email"])
    elif action == "restore":
        digest_event.include_in_email = True
        digest_event.save(update_fields=["include_in_email"])


@staff_member_required
@xframe_options_sameorigin
def digest_preview(request, issue_id):
    """Raw email HTML, loaded in an iframe on the digest page."""
    issue = get_object_or_404(DigestIssue, pk=issue_id)
    html, _ = render_digest(issue, unsubscribe_url="#")
    return HttpResponse(html)


PREVIEW_GROUPS = {
    "Signup": {
        "landing": "Home page",
        "check-email": "Check your inbox",
        "confirmation-email": "Confirmation email",
        "confirm": "Confirm your subscription",
        "thanks": "You’re in",
        "expired": "Expired confirmation link",
    },
    "Unsubscribe": {
        "unsubscribe": "Unsubscribe confirmation",
        "unsubscribed": "You’re unsubscribed",
        "already-unsubscribed": "Already unsubscribed",
        "invalid-link": "Broken unsubscribe link",
    },
    "Issues": {
        "archive": "Past issues",
        "latest": "Latest issue",
    },
}


@staff_member_required
@require_GET
def previews(request):
    return render(request, "dashboard/previews.html", {"groups": PREVIEW_GROUPS})


@staff_member_required
@require_GET
@xframe_options_sameorigin
def page_preview(request, page):
    """Render the public templates with sample data and no signup or send actions."""
    sample = Subscriber(email="reader@example.com")
    if page == "landing":
        response = render(request, "curator/landing.html", {"form": SignupForm()})
    elif page == "check-email":
        response = views.check_email(request)
    elif page == "confirmation-email":
        message = confirmation_message(sample.email, "test-token")
        response = HttpResponse(message.alternatives[0].content)
    elif page in ("confirm", "expired"):
        response = render(request, "curator/confirm.html", {"valid": page == "confirm"})
    elif page == "thanks":
        response = views.thanks(request)
    elif page in ("unsubscribe", "unsubscribed", "already-unsubscribed", "invalid-link"):
        if page != "unsubscribe":
            sample.status = Subscriber.Status.UNSUBSCRIBED
        response = render(request, "curator/unsubscribe.html", {
            "subscriber": sample,
            "just_unsubscribed": page == "unsubscribed",
            "invalid_link": page == "invalid-link",
        })
    elif page == "archive":
        response = views.issue_archive(request)
    elif page == "latest":
        latest = views.latest_sent_issue()
        if latest is None:
            return HttpResponse("No issues have been published yet.")
        response = views.issue_page(request, latest.target_start_date.isoformat())
    else:
        raise Http404
    response["Content-Security-Policy"] = "form-action 'none'; base-uri 'none'"
    return response


def _csv_text(value):
    # Keep user-supplied text from being interpreted as spreadsheet formulas.
    if value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _subscriber_csv(queryset, scope):
    if scope == "active":
        queryset = queryset.filter(status=Subscriber.Status.ACTIVE)

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="subscribers-{scope}.csv"'
    response["Cache-Control"] = "private, no-store"
    writer = csv.writer(response)
    writer.writerow(["Email", "Status", "Signed up", "Source", "Last email"])
    for subscriber in queryset.iterator():
        last_email = subscriber.last_email_sent_at
        writer.writerow([
            _csv_text(subscriber.email),
            subscriber.get_status_display(),
            timezone.localtime(subscriber.subscribed_at).isoformat(timespec="seconds"),
            _csv_text(subscriber.source),
            timezone.localtime(last_email).isoformat(timespec="seconds") if last_email else "",
        ])
    return response


@staff_member_required
@require_POST
def subscriber_status(request, subscriber_id):
    subscriber = get_object_or_404(Subscriber, pk=subscriber_id, region=_default_region())
    status = request.POST.get("status")
    if status not in Subscriber.Status.values:
        messages.error(request, "Choose a valid subscriber status.")
    elif status != subscriber.status:
        _set_subscriber_status(subscriber, status)
        messages.success(request, f"{subscriber.email} is now {subscriber.get_status_display()}.")

    return redirect(_subscriber_return_url(request))


def _set_subscriber_status(subscriber, status):
    subscriber.status = status
    subscriber.unsubscribed_at = timezone.now() if status == Subscriber.Status.UNSUBSCRIBED else None
    # A previous confirmation link must not activate a manually changed record.
    subscriber.confirmation_token = make_token()
    subscriber.save(update_fields=["status", "unsubscribed_at", "confirmation_token", "updated_at"])


def _subscriber_return_url(request, anchor=False):
    params = {}
    if request.POST.get("q"):
        params["q"] = request.POST["q"][:200]
    if request.POST.get("page", "").isdigit():
        params["page"] = request.POST["page"]
    if request.POST.get("status_filter") in Subscriber.Status.values:
        params["status"] = request.POST["status_filter"]
    url = reverse("dashboard:subscribers")
    if params:
        url += f"?{urlencode(params)}"
    return url + ("#subscriber-list" if anchor else "")


@staff_member_required
@require_POST
def bulk_subscriber_status(request):
    action = request.POST.get("action")
    target = Subscriber.Status.BLOCKED if action == "block" else (
        request.POST.get("target_status") if action == "apply" else None
    )
    ids = request.POST.getlist("subscriber_ids")
    if target not in Subscriber.Status.values:
        messages.error(request, "Choose a valid subscriber status.")
    elif not ids or len(ids) > 500 or any(len(value) > 20 or not value.isascii() or not value.isdigit() for value in ids):
        messages.error(request, "Select up to 500 subscribers from this page.")
    else:
        unique_ids = {int(value) for value in ids}
        with transaction.atomic():
            subscribers = list(Subscriber.objects.select_for_update().filter(
                region=_default_region(), pk__in=unique_ids,
            ))
            if len(subscribers) != len(unique_ids):
                messages.error(request, "Some selected subscribers are no longer available.")
            else:
                changed = 0
                for subscriber in subscribers:
                    if subscriber.status != target:
                        _set_subscriber_status(subscriber, target)
                        changed += 1
                label = dict(Subscriber.Status.choices)[target]
                messages.success(request, f"{changed} subscriber{'s' if changed != 1 else ''} changed to {label}.")
    return redirect(_subscriber_return_url(request, anchor=True))


@staff_member_required
def subscribers(request):
    region = _default_region()
    if request.method == "POST":
        to_email = (request.POST.get("test_email") or request.user.email or settings.ADMIN_EMAIL).strip()
        try:
            validate_email(to_email)
        except ValidationError:
            messages.error(request, "Enter a valid email address for the confirmation test.")
        else:
            try:
                if send_test_confirmation_email(to_email):
                    messages.success(request, f"Confirmation test email sent to {to_email}.")
                else:
                    messages.error(request, "The email backend did not send the confirmation test email.")
            except Exception:
                logger.exception("Confirmation test email failed")
                messages.error(request, "Could not send the confirmation test email. Check the email configuration and try again.")
        return redirect("dashboard:subscribers")
    queryset = region.subscribers.order_by("-subscribed_at", "-pk")
    export = request.GET.get("export")
    if export in ("active", "all"):
        return _subscriber_csv(queryset, export)

    query = request.GET.get("q", "").strip()[:200]
    filtered = queryset.filter(email__icontains=query) if query else queryset
    status_filter = request.GET.get("status", "")
    if status_filter in Subscriber.Status.values:
        filtered = filtered.filter(status=status_filter)
    else:
        status_filter = ""
    recent = Paginator(filtered, 500).get_page(request.GET.get("page"))
    counts = {
        "active": queryset.filter(status=Subscriber.Status.ACTIVE).count(),
        "unsubscribed": queryset.filter(status=Subscriber.Status.UNSUBSCRIBED).count(),
        "blocked": queryset.filter(status=Subscriber.Status.BLOCKED).count(),
        "total": queryset.count(),
    }
    return render(
        request,
        "dashboard/subscribers.html",
        {"counts": counts, "recent": recent, "query": query, "status_filter": status_filter, "statuses": Subscriber.Status.choices},
    )
from . import views
