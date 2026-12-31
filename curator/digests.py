"""Digest issue generation (spec §18).

The Thursday digest covers Friday–Sunday, with a small "coming up next week"
section when strong events exist. Drafts are never sent automatically.
"""

from datetime import datetime, time, timedelta

from django.db import transaction
from django.utils import timezone
from zoneinfo import ZoneInfo

from .models import DigestEvent, DigestIssue, Event, Region
from .time_formatting import digest_time_sort_key

NEXT_WEEK_MIN_SCORE = 8
TOP_PICKS_COUNT = 5
MAX_NEXT_WEEK = 5

CORE_CITIES = {"bloomington", "normal"}


@transaction.atomic
def duplicate_digest_issue(source):
    """Copy editorial content into an independent draft, without send history."""
    fields = (
        "region_id", "subject_line", "intro_text", "target_start_date",
        "target_end_date", "media_enabled", "media_url", "media_alt",
        "media_caption", "media_link", "media_placement",
    )
    issue = DigestIssue.objects.create(
        **{field: getattr(source, field) for field in fields},
        title=f"{source.title[:293]} (copy)",
        status=DigestIssue.Status.DRAFT,
        generated_at=timezone.now(),
    )
    sections = {}
    for section in source.custom_sections.all():
        sections[section.pk] = issue.custom_sections.create(
            title=section.title, intro_text=section.intro_text, position=section.position,
        )
    event_fields = (
        "event_id", "section", "position", "custom_title", "custom_time",
        "custom_location", "custom_blurb", "custom_price", "include_in_email", "manual_include", "featured",
    )
    for entry in source.digest_events.order_by("id"):
        issue.digest_events.create(
            **{field: getattr(entry, field) for field in event_fields},
            custom_section=sections.get(entry.custom_section_id),
        )
    return issue


def upcoming_weekend(region_tz, today=None):
    """-> (friday, sunday) of the weekend this digest covers."""
    today = today or timezone.now().astimezone(ZoneInfo(region_tz)).date()
    days_until_friday = (4 - today.weekday()) % 7  # Friday itself -> 0
    friday = today + timedelta(days=days_until_friday)
    return friday, friday + timedelta(days=2)


def pick_section(event):
    """First matching section by precedence. None = leave for top-picks pool.
    A rough first-pass sort — the curator can move anything in the builder."""
    categories = set(event.categories or [])
    city = (event.city or "").strip().lower()
    if city and city not in CORE_CITIES:
        return "worth_the_drive"
    if categories & {"family", "kids"}:
        return "family_fun"
    if categories & {"music", "date_night"}:
        return "music_nightlife"
    if categories & {"food_drink", "market", "festival"}:
        return "food_markets"
    if categories & {"outdoor", "sports"}:
        return "outdoors_active"
    if categories & {"arts_culture", "community", "educational"}:
        return "arts_community"
    return None


def selected_events_for_issue(region, friday, sunday):
    """Use the same inclusion rules for new drafts and draft updates."""
    tz = ZoneInfo(region.timezone)

    def window(day_from, day_to):
        return (
            datetime.combine(day_from, time.min, tzinfo=tz),
            datetime.combine(day_to + timedelta(days=1), time.min, tzinfo=tz),
        )

    weekend_start, weekend_end = window(friday, sunday)
    base = Event.objects.filter(region=region, status=Event.Status.APPROVED)
    weekend_events = list(
        base.filter(starts_at__gte=weekend_start, starts_at__lt=weekend_end)
        .order_by("-quality_score", "starts_at")
    )
    next_start, next_end = window(sunday + timedelta(days=1), sunday + timedelta(days=7))
    next_week_events = list(
        base.filter(
            starts_at__gte=next_start,
            starts_at__lt=next_end,
            quality_score__gte=NEXT_WEEK_MIN_SCORE,
        ).order_by("-quality_score", "starts_at")[:MAX_NEXT_WEEK]
    )
    return weekend_events, next_week_events


def thursday_events_for_issue(issue):
    """Approved events on the day before this issue's Friday, not yet linked."""
    tz = ZoneInfo(issue.region.timezone)
    thursday = issue.target_start_date - timedelta(days=1)
    start = datetime.combine(thursday, time.min, tzinfo=tz)
    end = datetime.combine(issue.target_start_date, time.min, tzinfo=tz)
    return Event.objects.filter(
        region=issue.region, status=Event.Status.APPROVED,
        starts_at__gte=start, starts_at__lt=end,
    ).exclude(digest_appearances__digest_issue=issue).order_by("starts_at", "canonical_title")


def issue_coverage_start(issue):
    """Use Thursday in displayed dates only while a selected event is visible."""
    tz = ZoneInfo(issue.region.timezone)
    thursday = issue.target_start_date - timedelta(days=1)
    start = datetime.combine(thursday, time.min, tzinfo=tz)
    end = datetime.combine(issue.target_start_date, time.min, tzinfo=tz)
    has_thursday = issue.digest_events.filter(
        include_in_email=True, manual_include=True,
        event__starts_at__gte=start, event__starts_at__lt=end,
    ).exists()
    return thursday if has_thursday else issue.target_start_date


def sync_issue_date_copy(issue):
    """Adjust generated title/subject when this draft includes Thursday."""
    friday, sunday = issue.target_start_date, issue.target_end_date
    thursday = friday - timedelta(days=1)
    normal_end = str(sunday.day) if friday.month == sunday.month else f"{sunday:%B} {sunday.day}"
    normal_title = f"{issue.region.name} Weekend Digest: {friday:%b} {friday.day}–{sunday.day}"
    expanded_title = f"{issue.region.name} Weekend Digest: {thursday:%b} {thursday.day}–{sunday:%b} {sunday.day}"
    normal_subject = f"Bloomington-Normal weekend events: {friday:%B} {friday.day} to {normal_end}"
    expanded_subject = f"Bloomington-Normal events: {thursday:%B} {thursday.day} to {sunday:%B} {sunday.day}"
    expanded = issue_coverage_start(issue) == thursday
    fields = []
    for suffix in ("", " (copy)"):
        previous = normal_title if expanded else expanded_title
        replacement = expanded_title if expanded else normal_title
        if issue.title == previous + suffix:
            issue.title = replacement + suffix
            fields.append("title")
            break
    previous = normal_subject if expanded else expanded_subject
    if issue.subject_line == previous:
        issue.subject_line = expanded_subject if expanded else normal_subject
        fields.append("subject_line")
    if fields:
        issue.save(update_fields=[*fields, "updated_at"])


def draft_event_changes(issue):
    """Events to add or hide when syncing an unsent draft."""
    weekend, next_week = selected_events_for_issue(
        issue.region, issue.target_start_date, issue.target_end_date
    )
    eligible = weekend + next_week
    eligible_ids = {event.pk for event in eligible}
    entries = list(issue.digest_events.select_related("event"))
    existing_ids = {entry.event_id for entry in entries}
    additions = [event for event in eligible if event.pk not in existing_ids]
    removals = [
        entry for entry in entries
        if entry.include_in_email and entry.event_id not in eligible_ids
        and (not entry.manual_include or entry.event.status != Event.Status.APPROVED)
    ]
    return additions, removals


@transaction.atomic
def sync_digest_issue(issue):
    """Update a draft's event roster while preserving its editorial decisions."""
    if issue.status != DigestIssue.Status.DRAFT:
        raise ValueError("Only drafts can be updated from events.")
    additions, removals = draft_event_changes(issue)
    next_position = issue.digest_events.count()
    for offset, event in enumerate(additions):
        issue.digest_events.create(
            event=event,
            section=pick_section(event) or "top_picks",
            position=next_position + offset,
        )
    if removals:
        issue.digest_events.filter(pk__in=[entry.pk for entry in removals]).update(include_in_email=False)
    issue.generated_at = timezone.now()
    issue.save(update_fields=["generated_at", "updated_at"])
    return len(additions), len(removals)


def generate_digest_issue(region_slug, start_date=None):
    """Create a draft DigestIssue from approved events. Returns the issue."""
    region = Region.objects.get(slug=region_slug)
    if start_date:
        friday = start_date
        sunday = friday + timedelta(days=2)
    else:
        friday, sunday = upcoming_weekend(region.timezone)
    # Approval is the inclusion decision; scores only determine weekend ordering.
    weekend_events, next_week_events = selected_events_for_issue(region, friday, sunday)

    end_date = str(sunday.day) if friday.month == sunday.month else f"{sunday:%B} {sunday.day}"
    date_range = f"{friday:%B} {friday.day} to {end_date}"
    issue = DigestIssue.objects.create(
        region=region,
        title=f"{region.name} Weekend Digest: {friday:%b} {friday.day}–{sunday.day}",
        subject_line=f"Bloomington-Normal weekend events: {date_range}",
        intro_text="Here are a few things worth leaving the house for.",
        status=DigestIssue.Status.DRAFT,
        target_start_date=friday,
        target_end_date=sunday,
        generated_at=timezone.now(),
    )

    # Out-of-area events always stay in "worth_the_drive" (their own section
    # in the email) — a high score must not promote them into the local pool.
    local_events = [e for e in weekend_events if pick_section(e) != "worth_the_drive"]
    top_picks = local_events[:TOP_PICKS_COUNT]
    placed = {e.pk for e in top_picks}
    sections = {"top_picks": list(top_picks)}
    for event in weekend_events:
        if event.pk in placed:
            continue
        section = pick_section(event) or "top_picks"
        bucket = sections.setdefault(section, [])
        bucket.append(event)
        placed.add(event.pk)
    if next_week_events:
        sections["next_week"] = next_week_events

    for section, events in sections.items():
        for position, event in enumerate(sorted(events, key=lambda event: (timezone.localtime(event.starts_at).date(), digest_time_sort_key(event.display_time, event.starts_at), event.pk))):
            DigestEvent.objects.create(
                digest_issue=issue, event=event, section=section, position=position
            )
    return issue
