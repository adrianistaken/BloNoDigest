import secrets

from django.db import models
from django.utils import timezone
from django.utils.timezone import now as tz_now

from .time_formatting import format_clock, normalize_event_time


def make_token():
    return secrets.token_urlsafe(32)


class TimestampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Region(TimestampedModel):
    name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    center_latitude = models.FloatField(null=True, blank=True)
    center_longitude = models.FloatField(null=True, blank=True)
    default_radius_miles = models.PositiveIntegerField(default=25)
    timezone = models.CharField(max_length=64, default="America/Chicago")
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class Subscriber(TimestampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending confirmation"
        ACTIVE = "active"
        UNSUBSCRIBED = "unsubscribed"
        BOUNCED = "bounced"
        COMPLAINED = "complained"
        BLOCKED = "blocked", "Blocked"

    region = models.ForeignKey(Region, on_delete=models.PROTECT, related_name="subscribers")
    email = models.EmailField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    subscribed_at = models.DateTimeField(default=timezone.now)
    unsubscribed_at = models.DateTimeField(null=True, blank=True)
    source = models.CharField(max_length=200, blank=True)  # referrer/UTM
    confirmation_token = models.CharField(max_length=64, default=make_token, unique=True)
    unsubscribe_token = models.CharField(max_length=64, default=make_token, unique=True)
    last_email_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["region", "email"], name="unique_subscriber_per_region"),
        ]

    def __str__(self):
        return self.email

    def unsubscribe(self):
        self.status = self.Status.UNSUBSCRIBED
        self.unsubscribed_at = timezone.now()
        self.save(update_fields=["status", "unsubscribed_at", "updated_at"])


class EventSource(TimestampedModel):
    class SourceType(models.TextChoices):
        TICKETMASTER_API = "ticketmaster_api"
        ICS = "ics"
        RSS = "rss"
        JSON_LD = "json_ld"
        HTML_CONFIG = "html_config"
        PLAYWRIGHT_CONFIG = "playwright_config"
        WHEREABOUTS_API = "whereabouts_api"
        MANUAL = "manual"

    class CrawlFrequency(models.TextChoices):
        DAILY = "daily"
        WEEKLY = "weekly"

    region = models.ForeignKey(Region, on_delete=models.CASCADE, related_name="sources")
    name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=100)
    source_type = models.CharField(max_length=30, choices=SourceType.choices)
    url = models.URLField(max_length=1000, blank=True)
    enabled = models.BooleanField(default=True)
    crawl_frequency = models.CharField(
        max_length=20, choices=CrawlFrequency.choices, default=CrawlFrequency.DAILY
    )
    parser_config = models.JSONField(default=dict, blank=True)
    notes = models.TextField(blank=True)
    reliability_score = models.IntegerField(default=0)
    last_fetched_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)
    last_error_message = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["region", "slug"], name="unique_source_slug_per_region"),
        ]

    def __str__(self):
        return f"{self.name} ({self.source_type})"

    @property
    def is_broken(self):
        """Broken = last attempt errored more recently than the last success."""
        if not self.last_error_at:
            return False
        return not self.last_success_at or self.last_error_at > self.last_success_at


class ImportRun(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending"
        RUNNING = "running"
        SUCCESS = "success"
        PARTIAL_SUCCESS = "partial_success"
        FAILED = "failed"

    class Trigger(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        MANUAL = "manual", "Manual"

    source = models.ForeignKey(EventSource, on_delete=models.CASCADE, related_name="import_runs")
    trigger = models.CharField(max_length=20, choices=Trigger.choices, default=Trigger.SCHEDULED)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    events_found_count = models.IntegerField(default=0)
    events_created_count = models.IntegerField(default=0)
    events_updated_count = models.IntegerField(default=0)
    events_rejected_count = models.IntegerField(default=0)
    error_message = models.TextField(blank=True)
    raw_log = models.TextField(blank=True)

    class Meta:
        ordering = ["-started_at"]

    def __str__(self):
        return f"{self.source.name} @ {self.started_at:%Y-%m-%d %H:%M} [{self.status}]"


class RawImportedEvent(models.Model):
    class ExtractionStatus(models.TextChoices):
        EXTRACTED = "extracted"
        NORMALIZED = "normalized"
        REJECTED = "rejected"
        ERROR = "error"

    import_run = models.ForeignKey(ImportRun, on_delete=models.CASCADE, related_name="raw_events")
    source = models.ForeignKey(EventSource, on_delete=models.CASCADE, related_name="raw_events")
    raw_payload_json = models.JSONField(default=dict, blank=True)
    raw_title = models.TextField(blank=True)
    raw_description = models.TextField(blank=True)
    raw_start = models.CharField(max_length=200, blank=True)
    raw_end = models.CharField(max_length=200, blank=True)
    raw_location = models.TextField(blank=True)
    raw_url = models.URLField(max_length=1000, blank=True)
    extraction_status = models.CharField(
        max_length=20, choices=ExtractionStatus.choices, default=ExtractionStatus.EXTRACTED
    )
    error_message = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.raw_title[:60] or f"raw#{self.pk}"


CATEGORY_CHOICES = [
    "family", "kids", "free", "cheap", "music", "food_drink", "outdoor",
    "arts_culture", "sports", "market", "festival", "date_night",
    "educational", "community", "other",
]


class Event(TimestampedModel):
    class Status(models.TextChoices):
        IMPORTED = "imported"
        NEEDS_REVIEW = "needs_review"
        APPROVED = "approved"
        REJECTED = "rejected"
        EXPIRED = "expired"
        DUPLICATE = "duplicate"

    region = models.ForeignKey(Region, on_delete=models.CASCADE, related_name="events")
    canonical_title = models.CharField(max_length=500)
    description = models.TextField(blank=True)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True, blank=True)
    time_is_known = models.BooleanField(default=True)  # spec §14: don't invent times
    timezone = models.CharField(max_length=64, default="America/Chicago")
    venue_name = models.CharField(max_length=300, blank=True)
    address_line = models.CharField(max_length=300, blank=True)
    city = models.CharField(max_length=100, blank=True)
    state = models.CharField(max_length=50, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    price_text = models.CharField(max_length=200, blank=True)
    price_min = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    price_max = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    source_url = models.URLField(max_length=1000, blank=True)
    image_url = models.URLField(max_length=1000, blank=True)
    primary_source = models.ForeignKey(
        EventSource, on_delete=models.SET_NULL, null=True, blank=True, related_name="primary_events"
    )
    categories = models.JSONField(default=list, blank=True)
    tags = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.NEEDS_REVIEW)
    quality_score = models.IntegerField(default=0)
    duplicate_group_key = models.CharField(max_length=300, blank=True, db_index=True)
    duplicate_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="duplicates"
    )
    editorial_notes = models.TextField(blank=True)
    # Durable newsletter copy. Imported source fields above may refresh on
    # every crawl; these curator-owned overrides never do.
    editorial_title = models.CharField(max_length=300, blank=True)
    editorial_time = models.CharField(max_length=50, blank=True)
    editorial_location = models.CharField(max_length=300, blank=True)
    editorial_price = models.CharField(max_length=100, blank=True)
    editorial_description = models.TextField(blank=True)
    approved_for_digest = models.BooleanField(default=False)
    last_seen_at = models.DateTimeField(default=tz_now)

    class Meta:
        ordering = ["starts_at"]
        indexes = [
            models.Index(fields=["region", "status", "starts_at"]),
        ]

    def __str__(self):
        return f"{self.canonical_title} @ {self.starts_at:%Y-%m-%d}"

    def save(self, *args, **kwargs):
        if kwargs.get("update_fields") is None or "editorial_time" in kwargs["update_fields"]:
            self.editorial_time = normalize_event_time(self.editorial_time)
        super().save(*args, **kwargs)

    @property
    def source_time_display(self):
        if not self.time_is_known or not self.starts_at:
            return ""
        return format_clock(timezone.localtime(self.starts_at))

    @property
    def display_time(self):
        custom = normalize_event_time(self.editorial_time)
        if custom == "-":
            return ""
        return custom or self.source_time_display

    @property
    def missing_data_warnings(self):
        warnings = []
        if not self.venue_name and not self.city and not self.address_line:
            warnings.append("missing location")
        if not self.description:
            warnings.append("missing description")
        if not self.source_url:
            warnings.append("missing source URL")
        if not self.time_is_known:
            warnings.append("time unknown")
        return warnings

    @property
    def location_display(self):
        parts = [p for p in (self.venue_name, self.city) if p]
        return ", ".join(parts) or self.address_line or "Location TBD"

    @property
    def has_editorial_copy(self):
        return any(
            (
                self.editorial_title,
                self.editorial_time,
                self.editorial_location,
                self.editorial_price,
                self.editorial_description,
            )
        )


class EventSourceLink(models.Model):
    """The same real-world event seen on an additional source (spec §10/§15)."""

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="source_links")
    source = models.ForeignKey(EventSource, on_delete=models.CASCADE, related_name="event_links")
    source_url = models.URLField(max_length=1000, blank=True)
    source_title = models.CharField(max_length=500, blank=True)
    source_payload_json = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["event", "source", "source_url"], name="unique_event_source_url"),
        ]


# Section labels for the category-based email layout. Keys are stable; only
# labels are display copy. Hidden Gem is curator-assigned, never automatic.
DIGEST_SECTIONS = [
    ("top_picks", "Top Picks"),
    ("family_fun", "Family Fun"),
    ("music_nightlife", "Music & Nightlife"),
    ("food_markets", "Food, Markets & Downtown"),
    ("outdoors_active", "Outdoors & Active"),
    ("arts_community", "Arts & Community"),
    ("hidden_gem", "Hidden Gem"),
    ("worth_the_drive", "Worth the Short Drive"),
    ("next_week", "Looking Ahead"),
]

class DigestIssue(TimestampedModel):
    class Status(models.TextChoices):
        DRAFT = "draft"
        REVIEWED = "reviewed"
        SENT = "sent"
        ARCHIVED = "archived"

    class MediaPlacement(models.TextChoices):
        AFTER_INTRO = "after_intro", "After the intro"
        BEFORE_FOOTER = "before_footer", "Before the footer"

    region = models.ForeignKey(Region, on_delete=models.CASCADE, related_name="digest_issues")
    title = models.CharField(max_length=300)
    subject_line = models.CharField(max_length=300)
    intro_text = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    target_start_date = models.DateField()
    target_end_date = models.DateField()
    generated_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    # Optional per-issue personality media block (design spec §16). Externally
    # hosted URL only — the app has no persistent file storage in production.
    media_enabled = models.BooleanField(default=False)
    media_url = models.URLField(max_length=1000, blank=True)
    media_alt = models.CharField(max_length=300, blank=True)
    media_caption = models.CharField(max_length=300, blank=True)
    media_link = models.URLField(max_length=1000, blank=True)
    media_placement = models.CharField(
        max_length=20, choices=MediaPlacement.choices, default=MediaPlacement.AFTER_INTRO
    )

    # Web-version HTML frozen at send time, so the public archive shows each
    # issue as it looked historically instead of re-rendering in the current
    # design. Refreshable on purpose from the dashboard (e.g. after a bug fix).
    rendered_html = models.TextField(blank=True)

    @property
    def media_active(self):
        return self.media_enabled and bool(self.media_url)

    @property
    def public_path(self):
        """URL path of this issue's public web version."""
        return f"/issues/{self.target_start_date:%Y-%m-%d}/"

    class Meta:
        ordering = ["-target_start_date"]

    def __str__(self):
        return self.title

    def sections_with_events(self):
        """Ordered [(section_key, label, [DigestEvent...]), ...] skipping empty sections."""
        by_section = {}
        for de in self.digest_events.filter(include_in_email=True).select_related("event").order_by("position", "id"):
            by_section.setdefault(de.section, []).append(de)
        return [(key, label, by_section[key]) for key, label in DIGEST_SECTIONS if key in by_section]


class SectionPreset(models.Model):
    """A reusable section title the curator can add to any issue with one
    click. Fully user-managed from the digest builder (seeded with a few
    starters); deleting a preset never touches sections already created."""

    title = models.CharField(max_length=100, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["title"]

    def __str__(self):
        return self.title


class DigestSection(models.Model):
    """A curator-created section for one issue ("Live music this weekend",
    "Fair food crawl"). Sections are per-issue and ad hoc — weeks differ, so
    the email's sections differ. Events without one sit in the day-by-day."""

    digest_issue = models.ForeignKey(DigestIssue, on_delete=models.CASCADE, related_name="custom_sections")
    title = models.CharField(max_length=100)
    intro_text = models.TextField(blank=True)
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self):
        return self.title


class DigestEvent(models.Model):
    digest_issue = models.ForeignKey(DigestIssue, on_delete=models.CASCADE, related_name="digest_events")
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="digest_appearances")
    section = models.CharField(max_length=30, choices=DIGEST_SECTIONS)
    position = models.PositiveIntegerField(default=0)
    custom_title = models.CharField(max_length=300, blank=True)
    custom_time = models.CharField(max_length=50, blank=True)
    custom_location = models.CharField(max_length=300, blank=True)
    custom_blurb = models.TextField(blank=True)
    custom_price = models.CharField(max_length=100, blank=True)
    include_in_email = models.BooleanField(default=True)
    # Explicitly selected for this issue outside the normal generation rules.
    manual_include = models.BooleanField(default=False)
    # Curator-pinned "Pick of the week" spotlight; when nothing is pinned the
    # email falls back to the highest-scoring event
    featured = models.BooleanField(default=False)
    # Placement: in a curator-created section, or (when null) in the
    # day-by-day spine. The legacy `section` field remains as import-time
    # category metadata.
    custom_section = models.ForeignKey(
        DigestSection, on_delete=models.SET_NULL, null=True, blank=True, related_name="digest_events"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["section", "position"]
        constraints = [
            models.UniqueConstraint(fields=["digest_issue", "event"], name="unique_event_per_digest"),
        ]

    TITLE_MAX_CHARS = 75

    def save(self, *args, **kwargs):
        if kwargs.get("update_fields") is None or "custom_time" in kwargs["update_fields"]:
            self.custom_time = normalize_event_time(self.custom_time)
        super().save(*args, **kwargs)

    @property
    def display_title(self):
        """Curator-written titles run verbatim; otherwise long source titles
        get a word-boundary cut so email cards stay scannable."""
        if self.custom_title:
            return self.custom_title
        title = (self.event.editorial_title or self.event.canonical_title or "").strip()
        if len(title) <= self.TITLE_MAX_CHARS:
            return title
        cut = title[: self.TITLE_MAX_CHARS]
        if " " in cut:
            cut = cut[: cut.rfind(" ")]
        return cut.rstrip(".,;:!-–—") + "…"

    @property
    def display_time(self):
        """Curator-entered time wins; a single "-" hides the time entirely;
        blank falls back to the imported time when it is known."""
        custom = normalize_event_time(self.custom_time)
        if custom == "-":
            return ""
        if custom:
            return custom
        return self.event.display_time

    # City is implied for local venues in a local digest; it only earns its
    # spot on the meta line when the event is outside the core towns.
    CORE_TOWNS = {"bloomington", "normal"}

    @property
    def display_location(self):
        if self.custom_location:
            return self.custom_location
        event = self.event
        if event.editorial_location:
            return event.editorial_location
        venue = (event.venue_name or "").strip()
        city = (event.city or "").strip()
        if venue:
            if city and city.lower() not in self.CORE_TOWNS:
                return f"{venue}, {city}"
            return venue
        return event.location_display

    @property
    def display_price(self):
        """Curator-entered price wins (sources sometimes stuff a paragraph in
        their price field); a single "-" hides the price entirely; blank
        falls back to the source's price text."""
        custom = (self.custom_price or self.event.editorial_price).strip()
        if custom == "-":
            return ""
        return custom or (self.event.price_text or "").strip()

    @property
    def blurb(self):
        """Descriptions always run in full; editorial copy wins over source copy."""
        if self.custom_blurb:
            return self.custom_blurb
        if self.event.editorial_description:
            return self.event.editorial_description
        return (self.event.description or "").strip()

    @property
    def blurb_source(self):
        """Identify whether the digest is using reviewed or imported copy."""
        if self.custom_blurb or self.event.editorial_description:
            return "custom"
        return "auto" if self.event.description else "empty"


class EmailSend(models.Model):
    class Status(models.TextChoices):
        SENT = "sent"
        FAILED = "failed"

    digest_issue = models.ForeignKey(DigestIssue, on_delete=models.CASCADE, related_name="email_sends")
    subscriber = models.ForeignKey(Subscriber, on_delete=models.CASCADE, related_name="email_sends")
    email_provider_message_id = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SENT)
    sent_at = models.DateTimeField(default=timezone.now)
    opened_at = models.DateTimeField(null=True, blank=True)
    clicked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Location(models.Model):
    """Permanent geocoding cache (spec §29). Populated when geocoding is enabled."""

    raw_address = models.CharField(max_length=500, unique=True)
    normalized_address = models.CharField(max_length=500, blank=True)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    provider = models.CharField(max_length=100, blank=True)
    geocoded_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.raw_address
