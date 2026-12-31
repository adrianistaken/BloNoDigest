from datetime import date, datetime, time, timedelta
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import requests
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .ai import shorten_event_description
from .digests import generate_digest_issue, pick_section, upcoming_weekend
from .emails import email_layout, render_digest, send_digest, retry_failed_digest, failed_digest_subscribers
from .ingest.categorize import categorize
from .ingest.connectors.base import RawEvent
from .ingest.connectors.html_config import HTMLConfigConnector
from .ingest.connectors.jsonld import extract_events_from_html
from .ingest.connectors.rss import parse_civicplus_description
from .ingest.dedupe import title_similarity, upsert_or_dedupe_event
from .ingest.fetch import fetch_url
from .ingest.normalize import (
    is_valid_event,
    normalize_datetime,
    normalize_event,
    normalize_title,
    normalize_url,
    parse_location_text,
    strip_html,
)
from .ingest.score import score_event
from .models import DigestIssue, EmailSend, Event, EventSource, ImportRun, Region, Subscriber

CT = ZoneInfo("America/Chicago")


def make_region():
    return Region.objects.create(
        name="Bloomington-Normal Area", slug="bloomington-normal", timezone="America/Chicago"
    )


def make_source(region, **kwargs):
    defaults = {"name": "Test Source", "slug": "test-source", "source_type": "ics", "url": "https://example.com/events.ics"}
    defaults.update(kwargs)
    return EventSource.objects.create(region=region, **defaults)


class NormalizeTests(TestCase):
    def test_title_whitespace_and_site_name(self):
        self.assertEqual(
            normalize_title("  Farmers   Market | Visit BN ", site_name="Visit BN"),
            "Farmers Market",
        )

    def test_strip_html(self):
        self.assertEqual(strip_html("<p>Live <b>music</b>\n tonight</p>"), "Live music tonight")

    def test_url_tracking_params_removed(self):
        url = "https://example.com/e/1?utm_source=x&utm_campaign=y&id=5&fbclid=abc"
        self.assertEqual(normalize_url(url), "https://example.com/e/1?id=5")

    def test_datetime_with_time(self):
        dt, known = normalize_datetime("July 11, 2026 9:00 AM", "America/Chicago")
        self.assertTrue(known)
        self.assertEqual((dt.year, dt.month, dt.day, dt.hour), (2026, 7, 11, 9))
        self.assertEqual(dt.tzinfo.key, "America/Chicago")

    def test_date_only_never_invents_time(self):
        dt, known = normalize_datetime(date(2026, 7, 11), "America/Chicago")
        self.assertFalse(known)
        self.assertEqual(dt.hour, 0)
        dt2, known2 = normalize_datetime("July 11, 2026", "America/Chicago")
        self.assertFalse(known2)

    def test_unparseable_date(self):
        dt, known = normalize_datetime("call for details", "America/Chicago")
        self.assertIsNone(dt)

    def test_yearless_dates_infer_nearest_occurrence(self):
        from django.utils import timezone as djtz

        today = djtz.localdate()
        # venue-style "Sat, Jul 25" (no year): assume this year when recent/upcoming
        dt, known = normalize_datetime("Sat, Jul 25", "America/Chicago")
        self.assertIsNotNone(dt)
        self.assertIn(dt.year, (today.year, today.year + 1))
        self.assertEqual((dt.month, dt.day), (7, 25))
        self.assertFalse(known)
        # a month/day far in the past rolls to next year
        past = today - timedelta(days=120)
        dt2, _ = normalize_datetime(past.strftime("%B %d"), "America/Chicago")
        self.assertEqual(dt2.year, today.year + 1)
        # fragments with no real month/day still fail
        self.assertIsNone(normalize_datetime("Every Tuesday at 5:00pm", "America/Chicago")[0])
        self.assertIsNone(normalize_datetime("Available for select events", "America/Chicago")[0])

    def test_parse_location_text(self):
        parsed = parse_location_text("Miller Park Zoo, 1020 S Morris Ave, Bloomington, IL")
        self.assertEqual(parsed["venue_name"], "Miller Park Zoo")
        self.assertEqual(parsed["address_line"], "1020 S Morris Ave")
        self.assertEqual(parsed["city"], "Bloomington")
        self.assertEqual(parsed["state"], "IL")

    def test_validation_requires_core_fields(self):
        region = make_region()
        source = make_source(region)
        raw = RawEvent(title="Concert", start="July 11, 2026 7pm", url="https://x.com/e", city="Normal")
        normalized = normalize_event(raw, source, region)
        self.assertTrue(is_valid_event(normalized)[0])

        missing_location = normalize_event(
            RawEvent(title="Concert", start="July 11, 2026 7pm", url="https://x.com/e"), source, region
        )
        ok, reason = is_valid_event(missing_location)
        self.assertFalse(ok)
        self.assertIn("location", reason)


class CategorizeTests(TestCase):
    def test_family_and_free(self):
        cats = categorize("Storytime for kids", "Fun crafts for kids", price_text="Free")
        self.assertIn("family", cats)
        self.assertIn("kids", cats)
        self.assertIn("free", cats)

    def test_cheap(self):
        cats = categorize("Trivia night", "come play", price_min=10)
        self.assertIn("cheap", cats)

    def test_date_night_requires_evening_and_not_kids(self):
        evening = datetime(2026, 7, 11, 19, 0, tzinfo=CT)
        cats = categorize("Jazz concert", "live jazz downtown", starts_at=evening)
        self.assertIn("date_night", cats)
        kid_cats = categorize("Kids concert", "family show for children", starts_at=evening)
        self.assertNotIn("date_night", kid_cats)

    def test_fallback_other(self):
        self.assertEqual(categorize("Quarterly gathering", ""), ["other"])


class DedupeTests(TestCase):
    def setUp(self):
        self.region = make_region()
        self.source_a = make_source(self.region, slug="a", name="Source A")
        self.source_b = make_source(self.region, slug="b", name="Source B")
        self.starts = timezone.now() + timedelta(days=3)

    def _normalized(self, source, **overrides):
        base = {
            "region": self.region,
            "canonical_title": "Downtown Farmers Market",
            "description": "Local vendors and produce.",
            "starts_at": self.starts,
            "ends_at": None,
            "time_is_known": True,
            "timezone": "America/Chicago",
            "venue_name": "Downtown Bloomington",
            "address_line": "",
            "city": "Bloomington",
            "state": "IL",
            "postal_code": "",
            "latitude": None,
            "longitude": None,
            "price_text": "Free",
            "price_min": 0,
            "price_max": None,
            "source_url": f"https://{source.slug}.example.com/market",
            "image_url": "",
            "primary_source": source,
            "tags": [],
        }
        base.update(overrides)
        return base

    def test_title_similarity(self):
        self.assertGreater(
            title_similarity("Downtown Farmers Market", "Downtown Farmers Market - Official Tickets"), 0.88
        )

    def test_same_source_reimport_updates(self):
        action1, event1 = upsert_or_dedupe_event(self._normalized(self.source_a), self.source_a, RawEvent())
        event1.editorial_description = "Local vendors, minus the sales pitch."
        event1.save(update_fields=["editorial_description"])
        action2, event2 = upsert_or_dedupe_event(
            self._normalized(self.source_a, description="Local vendors, produce, and food trucks."),
            self.source_a,
            RawEvent(),
        )
        self.assertEqual(action1, "created")
        self.assertEqual(action2, "updated")
        self.assertEqual(event1.pk, event2.pk)
        self.assertEqual(Event.objects.count(), 1)
        event2.refresh_from_db()
        self.assertEqual(event2.editorial_description, "Local vendors, minus the sales pitch.")

    def test_high_confidence_merges_with_source_link(self):
        _, canonical = upsert_or_dedupe_event(self._normalized(self.source_a), self.source_a, RawEvent())
        action, merged = upsert_or_dedupe_event(
            self._normalized(self.source_b, description="Local vendors and produce plus live music all morning."),
            self.source_b,
            RawEvent(payload={"src": "b"}),
        )
        self.assertEqual(action, "merged")
        self.assertEqual(merged.pk, canonical.pk)
        self.assertEqual(Event.objects.count(), 1)
        self.assertEqual(canonical.source_links.count(), 1)
        merged.refresh_from_db()
        self.assertIn("live music", merged.description)  # richer description kept

    def test_medium_confidence_flags_for_review(self):
        _, canonical = upsert_or_dedupe_event(self._normalized(self.source_a), self.source_a, RawEvent())
        action, flagged = upsert_or_dedupe_event(
            self._normalized(
                self.source_b,
                canonical_title="Farmers Market Downtown Blm",
                venue_name="",
                starts_at=self.starts + timedelta(hours=1),
                source_url="https://b.example.com/fm",
            ),
            self.source_b,
            RawEvent(),
        )
        self.assertEqual(action, "flagged")
        self.assertEqual(flagged.duplicate_of_id, canonical.pk)
        self.assertEqual(Event.objects.count(), 2)


class FetchTests(TestCase):
    @patch("curator.ingest.fetch.validate_url")
    @patch("curator.ingest.fetch.time.sleep")
    @patch("curator.ingest.fetch.requests.Session")
    def test_retries_temporary_rate_limit(self, session_class, sleep, validate):
        blocked = Mock(status_code=429, headers={})
        success = Mock(status_code=200, headers={})
        session_class.return_value.get.side_effect = [blocked, success]

        response = fetch_url("https://example.com/events")

        self.assertIs(response, success)
        self.assertEqual(session_class.return_value.get.call_count, 2)
        sleep.assert_called_once_with(1.5)
        success.raise_for_status.assert_called_once()


class ScoreTests(TestCase):
    def test_rich_weekend_event_outscores_vague_one(self):
        region = make_region()
        saturday = timezone.now() + timedelta(days=(5 - timezone.now().weekday()) % 7 + 7)
        rich = Event.objects.create(
            region=region,
            canonical_title="Downtown Bloomington Farmers Market",
            description="Local vendors, produce, food, and a good low-effort Saturday morning option.",
            starts_at=saturday.replace(hour=9),
            venue_name="Downtown Bloomington",
            city="Bloomington",
            source_url="https://example.com/market",
            price_text="Free",
            categories=["market", "free"],
        )
        vague = Event.objects.create(
            region=region,
            canonical_title="Meeting",
            starts_at=saturday.replace(hour=9),
            time_is_known=False,
            source_url="https://example.com/meeting",
        )
        self.assertGreater(score_event(rich), 10)
        self.assertLess(score_event(vague), score_event(rich) - 8)


class ConnectorExtractionTests(TestCase):
    def test_jsonld_extraction_with_graph_and_offers(self):
        html = """
        <html><head><script type="application/ld+json">
        {"@context": "https://schema.org", "@graph": [
          {"@type": "MusicEvent", "name": "Jazz Night",
           "startDate": "2026-07-11T19:00:00-05:00",
           "url": "/events/jazz-night",
           "location": {"@type": "Place", "name": "The Castle Theatre",
             "address": {"streetAddress": "209 E Washington St", "addressLocality": "Bloomington", "addressRegion": "IL"}},
           "offers": {"price": "12.00"}}
        ]}
        </script></head><body></body></html>
        """
        events = extract_events_from_html(html, base_url="https://example.com/page")
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.title, "Jazz Night")
        self.assertEqual(event.venue_name, "The Castle Theatre")
        self.assertEqual(event.city, "Bloomington")
        self.assertEqual(event.url, "https://example.com/events/jazz-night")
        self.assertEqual(event.price_min, 12.0)

    def test_html_config_extraction(self):
        region = make_region()
        source = make_source(
            region,
            source_type="html_config",
            parser_config={
                "event_card_selector": ".event-card",
                "title_selector": ".event-title",
                "date_selector": ".event-date",
                "location_selector": ".event-location",
                "link_selector": "a",
            },
        )
        html = """
        <div class="event-card">
          <a href="/e/1"><span class="event-title">Movie in the Park</span></a>
          <span class="event-date">July 10, 2026 8:30 PM</span>
          <span class="event-location">Miller Park, Bloomington</span>
        </div>
        """
        events = HTMLConfigConnector(source).extract_from_html(html, base_url="https://example.com")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].title, "Movie in the Park")
        self.assertEqual(events[0].url, "https://example.com/e/1")
        self.assertIn("July 10, 2026", events[0].start)

    def test_html_config_day_container_dates(self):
        """LibraryMarket-style grid: date on the day container, time on the card."""
        region = make_region()
        source = make_source(
            region,
            source_type="html_config",
            parser_config={
                "day_container_selector": ".calendar__day",
                "day_date_attr": "data-date",
                "event_card_selector": "article.event-card",
                "title_selector": ".lc-event__title",
                "date_selector": ".lc-event__date",
                "link_selector": ".lc-event__link",
            },
        )
        html = """
        <div class="calendar__day" data-date="2026-07-11">
          <article class="event-card">
            <h3 class="lc-event__title"><a class="lc-event__link" href="/event/lego-club">Lego Club</a></h3>
            <div class="lc-event__date">2:00 PM</div>
          </article>
          <article class="event-card">
            <h3 class="lc-event__title"><a class="lc-event__link" href="/event/book-sale">Book Sale</a></h3>
            <div class="lc-event__date">All Day</div>
          </article>
        </div>
        """
        events = HTMLConfigConnector(source).extract_from_html(html, base_url="https://lib.example.com")
        self.assertEqual(len(events), 2)
        timed = next(e for e in events if e.title == "Lego Club")
        self.assertEqual(timed.start, "2026-07-11 2:00 PM")
        self.assertEqual(timed.url, "https://lib.example.com/event/lego-club")
        all_day = next(e for e in events if e.title == "Book Sale")
        self.assertEqual(all_day.start, "2026-07-11")  # no invented time

    def test_html_config_link_template_and_time_range_start(self):
        """Webflow-style hidden lists (slug text, no anchor) and time ranges."""
        region = make_region()
        source = make_source(
            region,
            source_type="html_config",
            parser_config={
                "event_card_selector": ".show-item",
                "title_selector": ".show-name",
                "date_selector": ".show-date",
                "time_selector": ".show-time",
                "time_take_start": True,
                "link_text_selector": ".show-slug",
                "link_template": "https://venue.example.com/shows/{text}",
            },
        )
        html = """
        <div class="show-item">
          <div class="show-name">Big Band Night</div>
          <div class="show-date">November 1, 2026</div>
          <div class="show-time">7:30pm – 10:00pm</div>
          <div class="show-slug">big-band-night-01-nov</div>
        </div>
        """
        events = HTMLConfigConnector(source).extract_from_html(html)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].url, "https://venue.example.com/shows/big-band-night-01-nov")
        self.assertEqual(events[0].start, "November 1, 2026 7:30pm")  # range start only

    def test_jsonld_image_extraction(self):
        html = """
        <script type="application/ld+json">
        {"@type": "Event", "name": "Art Fair", "startDate": "2026-07-11",
         "location": {"name": "Museum"}, "image": ["/img/fair.jpg"]}
        </script>
        """
        events = extract_events_from_html(html, base_url="https://example.com/events")
        self.assertEqual(events[0].image_url, "https://example.com/img/fair.jpg")

    def test_whereabouts_occurrence_expansion(self):
        from .ingest.connectors.whereabouts import expand_item

        item = {
            "_id": "abc",
            "type": "RECURRING",
            "startDate": "2026-07-11",
            "occurrences": ["2026-07-11", "2026-07-18", "2026-09-05"],
            "ticketUrl": "https://example.com/market",
            "price": "",
            "title": {"en": "Farmers Market"},
            "description": {"en": "Local vendors."},
            "schedules": [{"allDay": False, "timeSlots": [{"from": "07:30", "to": "12:00"}]}],
            "tags": {"global": [{"name": {"en": "Outdoor"}, "tagGroup": {"key": "FOOD_DRINK"}}]},
            "eventLocations": [{
                "venue": {"en": "Downtown Bloomington"},
                "contact": {"address": {
                    "line1": "115 E Washington St", "city": "Bloomington",
                    "subdivision": "Illinois", "postalCode": "61701",
                    "location": {"coordinates": [-88.99, 40.48]},
                }},
            }],
            "eventOrganizer": {},
        }
        events = list(expand_item(item, "2026-07-09", "2026-07-30", fallback_url="https://visitbn.org/events/"))
        self.assertEqual(len(events), 2)  # 09-05 falls outside the window
        first = events[0]
        self.assertEqual(first.title, "Farmers Market")
        self.assertEqual(first.start, "2026-07-11 07:30")
        self.assertEqual(first.end, "2026-07-11 12:00")
        self.assertEqual(first.venue_name, "Downtown Bloomington")
        self.assertEqual(first.state, "IL")
        self.assertEqual(first.latitude, 40.48)
        self.assertIn("Outdoor", first.tags)

    def test_civicplus_rss_description(self):
        description = (
            "<strong>Event date:</strong> July 10, 2026 <br>"
            "<strong>Event Time: </strong>06:00 PM - 09:00 PM<br>"
            "<strong>Location:</strong> <br>Uptown Circle, Normal, IL 61761<br>"
            "<strong>Description:</strong> Live music on the circle."
        )
        parsed = parse_civicplus_description(description)
        self.assertEqual(parsed["start"], "July 10, 2026 06:00 PM")
        self.assertIn("Normal", parsed["location_text"])
        self.assertIn("Live music", parsed["description"])


@override_settings(EMAIL_SEND_ASYNC=False)  # synchronous sends so mail.outbox is assertable
class SignupTests(TestCase):
    def setUp(self):
        self.region = make_region()

    def signup(self, email="person@example.com", **fields):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post("/", {"email": email, **fields})

    def test_signup_creates_subscriber_and_redirects(self):
        response = self.signup()
        self.assertRedirects(response, "/check-email/")
        self.assertContains(self.client.get("/check-email/"), "Not spam")
        subscriber = Subscriber.objects.get(email="person@example.com")
        self.assertEqual(subscriber.status, "pending")
        self.assertEqual(subscriber.region, self.region)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        html, mimetype = message.alternatives[0]
        self.assertEqual(mimetype, "text/html")
        path = f"/confirm/{subscriber.confirmation_token}/"
        self.assertIn(path, html)
        self.assertIn(path, message.body)
        self.assertNotIn("List-Unsubscribe", message.extra_headers)
        preview = self.client.get(path)
        self.assertContains(preview, "One last step to subscribe.")
        self.assertContains(preview, "Confirm my subscription")
        self.assertNotContains(preview, "requestSubmit()")
        clicked = self.client.get(
            path, HTTP_SEC_FETCH_USER="?1", HTTP_SEC_FETCH_MODE="navigate",
            HTTP_SEC_FETCH_DEST="document",
        )
        self.assertContains(clicked, "requestSubmit()")
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, "pending")
        self.assertRedirects(self.client.post(path), "/thanks/")
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, "active")
        self.assertEqual(len(mail.outbox), 1)

    def test_honeypot_stores_nothing(self):
        response = self.client.post("/", {"email": "bot@example.com", "website": "spam.biz"})
        self.assertRedirects(response, "/check-email/")
        self.assertEqual(Subscriber.objects.count(), 0)

    def test_duplicate_signup_is_idempotent(self):
        self.signup()
        self.signup("Person@Example.com")
        self.assertEqual(Subscriber.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_only_confirmed_subscribers_receive_digest(self):
        self.signup()
        Subscriber.objects.create(region=self.region, email="existing@example.com")
        self.signup("existing@example.com")
        issue = generate_digest_issue(self.region.slug)
        self.assertEqual(send_digest(issue), (1, 0))
        self.assertEqual([msg.to for msg in mail.outbox], [
            ["person@example.com"], ["existing@example.com"],
        ])

    def test_unsubscribe_requires_confirmation_click(self):
        subscriber = Subscriber.objects.create(region=self.region, email="person@example.com")
        url = f"/unsubscribe/{subscriber.unsubscribe_token}/"

        # GET (or a link-prefetching mail scanner) must NOT unsubscribe
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Yes, unsubscribe me")
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, "active")

        # the explicit confirmation POST does
        response = self.client.post(url)
        self.assertContains(response, "You're unsubscribed")
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, "unsubscribed")

        # revisiting afterwards shows the already-unsubscribed state
        self.assertContains(self.client.get(url), "Already unsubscribed")

    def test_resubscribe_after_unsubscribe(self):
        self.signup()
        subscriber = Subscriber.objects.get()
        old_path = f"/confirm/{subscriber.confirmation_token}/"
        self.client.post(old_path)
        subscriber.refresh_from_db()
        unsubscribe_path = f"/unsubscribe/{subscriber.unsubscribe_token}/"
        self.client.post(unsubscribe_path)
        self.signup()
        self.assertEqual(len(mail.outbox), 2)
        self.client.post(old_path)
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, "pending")
        self.client.post(f"/confirm/{subscriber.confirmation_token}/")
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, "active")
        self.assertIsNone(subscriber.unsubscribed_at)
        self.assertContains(self.client.get(unsubscribe_path), "Yes, unsubscribe me")
        self.assertContains(self.client.post(unsubscribe_path), "You're unsubscribed")

    def test_expired_link_and_resend(self):
        self.signup()
        subscriber = Subscriber.objects.get()
        subscriber.subscribed_at -= timedelta(hours=49)
        subscriber.save(update_fields=["subscribed_at"])
        self.client.post(f"/confirm/{subscriber.confirmation_token}/")
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, "pending")
        self.signup()
        self.assertEqual(len(mail.outbox), 2)
        self.assertNotEqual(mail.outbox[0].body, mail.outbox[1].body)

    @override_settings(
        TURNSTILE_SITE_KEY="site", TURNSTILE_SECRET_KEY="secret",
        SITE_BASE_URL="https://blonodigest.com",
    )
    @patch("curator.forms.requests.post")
    def test_turnstile_checks_both_forms_before_sending(self, verify):
        self.assertContains(self.client.get("/"), 'data-appearance="interaction-only"', count=2)
        self.signup()
        verify.return_value.json.return_value = {"success": False}
        self.signup(**{"cf-turnstile-response": "invalid"})
        verify.return_value.json.return_value = {
            "success": True, "action": "signup", "hostname": "another.example.com",
        }
        self.signup(**{"cf-turnstile-response": "wrong-host"})
        self.assertEqual(Subscriber.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)
        verify.return_value.json.return_value = {
            "success": True, "action": "signup", "hostname": "blonodigest.com",
        }
        self.signup(**{"cf-turnstile-response": "valid"})
        self.assertEqual(Subscriber.objects.get().status, "pending")
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(
        SITE_BASE_URL="https://blonodigest.com",
        EMAIL_BACKEND="curator.email_backend.ResendAPIBackend",
        EMAIL_PROVIDER_API_KEY="test",
    )
    @patch("curator.email_backend.requests.post")
    def test_resend_one_click_unsubscribe(self, send):
        subscriber = Subscriber.objects.create(region=self.region, email="person@example.com")
        path = f"/unsubscribe/{subscriber.unsubscribe_token}/"
        issue = generate_digest_issue(self.region.slug)
        self.assertEqual(send_digest(issue), (1, 0))
        self.assertEqual(send.call_count, 1)
        for call in send.call_args_list:
            headers = call.kwargs["json"]["headers"]
            self.assertEqual(headers["List-Unsubscribe"], f"<https://blonodigest.com{path}>")
            self.assertEqual(headers["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")

        client = Client(enforce_csrf_checks=True)
        self.assertContains(client.get(path), "Yes, unsubscribe me")
        self.assertEqual(client.post(path).status_code, 403)
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, "active")
        response = client.post(
            path, "List-Unsubscribe=One-Click", content_type="application/x-www-form-urlencoded"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, "unsubscribed")

    def test_test_email_unsubscribe_link_is_safe_preview(self):
        subscriber = Subscriber.objects.create(region=self.region, email="preview@example.com")
        for method in (self.client.get, self.client.post):
            response = method("/unsubscribe/test-token/")
            self.assertContains(response, "This was a test email.")
            self.assertContains(response, "No subscription has been changed.")
            self.assertNotContains(response, "Yes, unsubscribe me")
            self.assertNotContains(response, subscriber.email)
            subscriber.refresh_from_db()
            self.assertEqual(subscriber.status, "active")
            self.assertIsNone(subscriber.unsubscribed_at)

    def test_unknown_unsubscribe_token_still_returns_not_found(self):
        response = self.client.get("/unsubscribe/unknown-token/")
        self.assertContains(response, "This unsubscribe link no longer works", status_code=404)
        self.assertContains(response, "mailto:hello@blonodigest.com", status_code=404)

    def test_health(self):
        self.assertEqual(self.client.get("/health/").json()["status"], "ok")


@override_settings(DEFAULT_REGION_SLUG="bloomington-normal")
class DigestTests(TestCase):
    def setUp(self):
        self.region = make_region()
        self.friday, self.sunday = upcoming_weekend("America/Chicago")

    def _event(self, title, day_offset=0, hour=10, status="approved", score=10, **kwargs):
        starts = datetime.combine(self.friday, datetime.min.time(), tzinfo=CT) + timedelta(
            days=day_offset, hours=hour
        )
        kwargs.setdefault("city", "Bloomington")
        return Event.objects.create(
            region=self.region,
            canonical_title=title,
            starts_at=starts,
            status=status,
            quality_score=score,
            source_url="https://example.com/e",
            **kwargs,
        )

    def test_generation_includes_approved_events_regardless_of_score(self):
        self._event("Farmers Market", day_offset=1, hour=9, categories=["market", "free"])
        self._event("Jazz Night", day_offset=0, hour=19, categories=["music", "date_night"])
        self._event("Rejected thing", status="rejected")
        self._event("Low quality", score=2)
        self._event("Next week concert", day_offset=5, hour=19, score=12, categories=["music"])

        issue = generate_digest_issue("bloomington-normal")
        titles = [de.event.canonical_title for de in issue.digest_events.all()]
        self.assertIn("Farmers Market", titles)
        self.assertIn("Jazz Night", titles)
        self.assertIn("Next week concert", titles)
        self.assertNotIn("Rejected thing", titles)
        self.assertIn("Low quality", titles)
        next_week = issue.digest_events.get(event__canonical_title="Next week concert")
        self.assertEqual(next_week.section, "next_week")

    def test_thursday_event_can_be_added_to_one_draft_and_survives_sync(self):
        thursday = self._event("New Years Eve event", day_offset=-1, hour=19)
        issue = generate_digest_issue(self.region.slug, start_date=self.friday)
        other_issue = generate_digest_issue(self.region.slug, start_date=self.friday)
        self.assertFalse(issue.digest_events.filter(event=thursday).exists())
        self.client.force_login(User.objects.create_user("holiday-editor", is_staff=True))
        url = f"/admin-dashboard/digests/{issue.pk}/"

        page = self.client.get(url)
        self.assertContains(page, "Add selected to this draft")
        self.assertContains(page, thursday.canonical_title)
        self.client.post(url, {"action": "add_thursday_events", "event_ids": [thursday.pk]})
        entry = issue.digest_events.get(event=thursday)
        self.assertTrue(entry.manual_include)
        self.assertTrue(entry.include_in_email)
        self.assertFalse(other_issue.digest_events.filter(event=thursday).exists())
        issue.refresh_from_db()
        self.assertIn(f"{(self.friday - timedelta(days=1)):%B} {(self.friday - timedelta(days=1)).day}", issue.subject_line)
        self.assertIn(f"{(self.friday - timedelta(days=1)):%b} {(self.friday - timedelta(days=1)).day}", issue.title)
        self.assertIn(f"{self.friday:%B} {self.friday.day}", other_issue.subject_line)
        html, _ = render_digest(issue, "#")
        self.assertIn(thursday.canonical_title, html)
        self.assertIn(f'{(self.friday - timedelta(days=1)):%a}, {(self.friday - timedelta(days=1)):%b} {(self.friday - timedelta(days=1)).day} &ndash;', html)
        self.assertIn("Events Around", html)
        self.client.post(url, {"action": "send_test", "test_email": "editor@example.com"})
        self.assertEqual(mail.outbox[-1].subject, issue.subject_line)

        self.client.post(url, {"action": "sync_events"})
        entry.refresh_from_db()
        self.assertTrue(entry.include_in_email)
        self.assertNotContains(self.client.get(url), "Add selected to this draft")

        thursday.status = Event.Status.REJECTED
        thursday.save(update_fields=["status"])
        self.client.post(url, {"action": "sync_events"})
        entry.refresh_from_db()
        self.assertFalse(entry.include_in_email)
        issue.refresh_from_db()
        self.assertIn(f"{self.friday:%B} {self.friday.day}", issue.subject_line)
        self.assertIn("This Weekend Around", render_digest(issue, "#")[0])

    def test_custom_subject_survives_thursday_addition(self):
        thursday = self._event("New Years Eve event", day_offset=-1)
        issue = generate_digest_issue(self.region.slug, start_date=self.friday)
        issue.subject_line = "Our New Year picks"
        issue.save(update_fields=["subject_line"])
        self.client.force_login(User.objects.create_user("holiday-editor", is_staff=True))
        self.client.post(
            f"/admin-dashboard/digests/{issue.pk}/",
            {"action": "add_thursday_events", "event_ids": [thursday.pk]},
        )
        issue.refresh_from_db()
        self.assertEqual(issue.subject_line, "Our New Year picks")

    def test_thursday_add_rejects_other_dates_regions_and_sent_issues(self):
        thursday = self._event("Approved Thursday", day_offset=-1)
        weekend = self._event("Already included")
        unapproved = self._event("Unapproved Thursday", day_offset=-1, status=Event.Status.NEEDS_REVIEW)
        other_region = Region.objects.create(name="Other", slug="other")
        foreign = Event.objects.create(
            region=other_region, canonical_title="Other region Thursday",
            starts_at=thursday.starts_at, status=Event.Status.APPROVED,
        )
        issue = generate_digest_issue(self.region.slug, start_date=self.friday)
        self.client.force_login(User.objects.create_user("holiday-editor", is_staff=True))
        url = f"/admin-dashboard/digests/{issue.pk}/"

        self.client.post(url, {"action": "add_thursday_events", "event_ids": [thursday.pk, weekend.pk]})
        self.assertFalse(issue.digest_events.filter(event=thursday).exists())
        for event in (unapproved, foreign):
            self.client.post(url, {"action": "add_thursday_events", "event_ids": [event.pk]})
            self.assertFalse(issue.digest_events.filter(event=event).exists())

        issue.status = DigestIssue.Status.SENT
        issue.save(update_fields=["status"])
        self.client.post(url, {"action": "add_thursday_events", "event_ids": [thursday.pk]})
        self.assertFalse(issue.digest_events.filter(event=thursday).exists())

    def test_digest_events_follow_start_time_after_generation_and_placement(self):
        late = self._event("Late event", hour=19, score=20)
        early = self._event("Early event", hour=9, score=1)
        issue = generate_digest_issue(self.region.slug, start_date=self.friday)
        self.assertEqual(
            list(issue.digest_events.order_by("position").values_list("event_id", flat=True)),
            [early.pk, late.pk],
        )
        days, _ = email_layout(issue)
        self.assertEqual([de.event_id for de in days[0]["events"]], [early.pk, late.pk])

        section = issue.custom_sections.create(title="Selected events", position=0)
        for entry in issue.digest_events.all():
            entry.custom_section = section
            entry.save(update_fields=["custom_section"])
        _, sections = email_layout(issue)
        self.assertEqual([de.event_id for de in sections[0]["events"]], [early.pk, late.pk])

    def test_copy_desk_time_controls_digest_order(self):
        late = self._event("Late event", hour=19)
        early = self._event("Early event", hour=9)
        issue = generate_digest_issue(self.region.slug, start_date=self.friday)
        late.editorial_time = "Doors 7pm"
        late.save(update_fields=["editorial_time"])
        early_entry = issue.digest_events.get(event=early)
        early_entry.custom_time = "8pm"
        early_entry.save(update_fields=["custom_time"])
        days, _ = email_layout(issue)
        self.assertEqual([de.event_id for de in days[0]["events"]], [late.pk, early.pk])

    def test_weekend_sections_do_not_drop_approved_overflow(self):
        for categories, city in [([], "Bloomington"), (["family"], "Normal"), ([], "Peoria")]:
            with self.subTest(categories=categories, city=city):
                Event.objects.all().delete()
                events = [
                    self._event(f"Approved event {i}", categories=categories, city=city)
                    for i in range(20)
                ]
                manual = self._event(
                    "Iron Ninja Games", day_offset=2, hour=0, score=0,
                    time_is_known=False, editorial_time="4–6pm",
                    categories=categories, city=city,
                )
                issue = generate_digest_issue(self.region.slug, start_date=self.friday)
                self.assertCountEqual(
                    issue.digest_events.values_list("event_id", flat=True),
                    [event.pk for event in events] + [manual.pk],
                )
                html, _ = render_digest(issue, "#")
                self.assertIn("Iron Ninja Games", html)
                self.assertIn("4-6pm", html)

    def test_duplicate_copies_content_and_sections_without_send_history(self):
        event = self._event("Original event")
        issue = generate_digest_issue(self.region.slug)
        issue.status = "sent"
        issue.sent_at = timezone.now()
        issue.rendered_html = "Old public snapshot"
        issue.media_enabled = True
        issue.media_url = "https://example.com/image.png"
        issue.save()
        section = issue.custom_sections.create(title="My picks", intro_text="This week's favorites.", position=3)
        issue.custom_sections.create(title="Empty section", position=4)
        entry = issue.digest_events.get(event=event)
        entry.custom_section = section
        entry.custom_title = "Edited title"
        entry.custom_time = "Noon"
        entry.custom_location = "My venue"
        entry.custom_blurb = "My description"
        entry.custom_price = "$5"
        entry.featured = True
        entry.include_in_email = False
        entry.manual_include = True
        entry.save()
        self.client.force_login(User.objects.create_user("copy-editor", is_staff=True))
        url = f"/admin-dashboard/digests/{issue.pk}/"
        for page in ["/admin-dashboard/digests/", url]:
            response = self.client.get(page)
            self.assertContains(response, 'value="duplicate_issue"')
            self.assertContains(response, "return confirm('Duplicate this digest")
        response = self.client.post(url, {"action": "duplicate_issue"})
        duplicate = DigestIssue.objects.exclude(pk=issue.pk).get()
        self.assertRedirects(response, f"/admin-dashboard/digests/{duplicate.pk}/")
        self.assertEqual(duplicate.status, "draft")
        self.assertIsNone(duplicate.sent_at)
        self.assertEqual(duplicate.rendered_html, "")
        self.assertEqual(duplicate.title, f"{issue.title} (copy)")
        for field in ["subject_line", "intro_text", "target_start_date", "target_end_date", "media_enabled", "media_url"]:
            self.assertEqual(getattr(duplicate, field), getattr(issue, field))
        copied = duplicate.digest_events.get()
        for field in ["event_id", "section", "position", "custom_title", "custom_time", "custom_location", "custom_blurb", "custom_price", "featured", "include_in_email", "manual_include"]:
            self.assertEqual(getattr(copied, field), getattr(entry, field))
        self.assertNotEqual(copied.custom_section_id, section.pk)
        self.assertEqual(copied.custom_section.digest_issue_id, duplicate.pk)
        self.assertEqual(copied.custom_section.intro_text, section.intro_text)
        self.assertEqual(duplicate.custom_sections.count(), 2)
        duplicate.delete()
        issue.refresh_from_db()
        self.assertEqual(issue.status, "sent")
        self.assertTrue(issue.digest_events.filter(pk=entry.pk).exists())
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())

    def test_update_draft_from_events_keeps_editorial_layout(self):
        original = self._event("Original event")
        issue = generate_digest_issue(self.region.slug)
        section = issue.custom_sections.create(title="My picks", position=0)
        entry = issue.digest_events.get(event=original)
        entry.custom_section = section
        entry.custom_title = "My custom title"
        entry.save()
        added = self._event("Newly approved event", day_offset=1)
        original.status = Event.Status.REJECTED
        original.save()
        self.client.force_login(User.objects.create_user("draft-editor", is_staff=True))

        url = f"/admin-dashboard/digests/{issue.pk}/"
        preview = self.client.get(url)
        self.assertContains(preview, "Update draft from events")
        self.assertContains(preview, "Newly approved event")
        response = self.client.post(url, {"action": "sync_events"})
        self.assertRedirects(response, url)

        entry.refresh_from_db()
        self.assertFalse(entry.include_in_email)
        self.assertEqual(entry.custom_section_id, section.pk)
        self.assertEqual(entry.custom_title, "My custom title")
        self.assertTrue(issue.digest_events.filter(event=added, include_in_email=True).exists())

    def test_copy_edits_show_in_existing_draft_without_regeneration(self):
        event = self._event("Copy change event", description="Old source copy")
        issue = generate_digest_issue(self.region.slug)
        event.editorial_description = "Updated newsletter wording"
        event.save()
        html, _ = render_digest(issue, "#")
        self.assertIn("Updated newsletter wording", html)

    def test_duplicate_requires_staff_and_post(self):
        issue = generate_digest_issue(self.region.slug)
        url = f"/admin-dashboard/digests/{issue.pk}/"
        self.client.post(url, {"action": "duplicate_issue"})
        self.client.force_login(User.objects.create_user("copy-regular"))
        self.client.post(url, {"action": "duplicate_issue"})
        self.client.force_login(User.objects.create_user("copy-staff", is_staff=True))
        self.client.get(url, {"action": "duplicate_issue"})
        self.assertEqual(DigestIssue.objects.count(), 1)

    def test_delete_draft_preserves_events_and_other_digests(self):
        event = self._event("Keep original event")
        issue = generate_digest_issue(self.region.slug)
        other = generate_digest_issue(self.region.slug)
        self.client.force_login(User.objects.create_user("draft-editor", is_staff=True))
        url = f"/admin-dashboard/digests/{issue.pk}/"
        for page in ["/admin-dashboard/digests/", url]:
            response = self.client.get(page)
            self.assertContains(response, 'value="delete_draft"')
            self.assertContains(response, "return confirm('Delete this draft?")
        self.client.get(url, {"action": "delete_draft"})
        self.assertTrue(DigestIssue.objects.filter(pk=issue.pk).exists())
        response = self.client.post(url, {"action": "delete_draft"})
        self.assertRedirects(response, "/admin-dashboard/digests/")
        self.assertFalse(DigestIssue.objects.filter(pk=issue.pk).exists())
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())
        self.assertTrue(other.digest_events.filter(event=event).exists())

    def test_delete_draft_rejects_non_drafts_and_requires_staff(self):
        issue = generate_digest_issue(self.region.slug)
        url = f"/admin-dashboard/digests/{issue.pk}/"
        self.assertEqual(self.client.post(url, {"action": "delete_draft"}).status_code, 302)
        self.assertTrue(DigestIssue.objects.filter(pk=issue.pk).exists())
        self.client.force_login(User.objects.create_user("regular-user"))
        self.assertEqual(self.client.post(url, {"action": "delete_draft"}).status_code, 302)
        self.assertTrue(DigestIssue.objects.filter(pk=issue.pk).exists())
        self.client.force_login(User.objects.create_user("staff-editor", is_staff=True))
        for status in ["sent", "reviewed", "archived"]:
            issue.status = status
            issue.save()
            self.assertNotContains(self.client.get(url), 'value="delete_draft"')
            self.assertNotContains(self.client.get("/admin-dashboard/digests/"), 'value="delete_draft"')
            response = self.client.post(url, {"action": "delete_draft"})
            self.assertRedirects(response, url)
            self.assertTrue(DigestIssue.objects.filter(pk=issue.pk, status=status).exists())

    def test_source_and_custom_blurbs_run_verbatim(self):
        long_description = "word " * 100
        event = self._event("Wordy Event", day_offset=1, description=long_description.strip())
        issue = generate_digest_issue("bloomington-normal")
        de = issue.digest_events.get(event=event)
        self.assertEqual(de.blurb, long_description.strip())
        html, _ = render_digest(issue, "#")
        self.assertIn(long_description.strip(), html)
        de.custom_blurb = "x" * 300
        self.assertEqual(len(de.blurb), 300)

    def test_descriptions_are_full_in_every_section(self):
        sentenced = self._event(
            "Sentence Event",
            day_offset=1,
            description=(
                "First sentence here. Second sentence is a bit longer than the first. "
                "This third sentence is deliberately long enough to push the whole "
                "description well past the one hundred forty character budget."
            ),
        )
        gig = self._event(
            "Bar Gig", day_offset=1, hour=21, categories=["music"],
            description="Promo copy " * 30,
        )
        issue = generate_digest_issue("bloomington-normal")

        de = issue.digest_events.get(event=sentenced)
        self.assertEqual(de.blurb_source, "auto")
        self.assertEqual(de.blurb, sentenced.description)

        de_gig = issue.digest_events.get(event=gig)
        de_gig.section = "music_nightlife"
        de_gig.save(update_fields=["section"])
        self.assertEqual(de_gig.blurb, gig.description.strip())
        self.assertEqual(de_gig.blurb_source, "auto")
        de_gig.custom_blurb = "Loud, sweaty, and worth it."
        self.assertEqual(de_gig.blurb, "Loud, sweaty, and worth it.")
        self.assertEqual(de_gig.blurb_source, "custom")

    def test_display_price_override_and_hide(self):
        event = self._event(
            "Tote Bag Workshop", day_offset=1, hour=18,
            price_text="$40 per person/$75 per couple Participants must register on the website.",
        )
        issue = generate_digest_issue("bloomington-normal")
        de = issue.digest_events.get(event=event)
        # defaults to the source's (messy) price text
        self.assertIn("$40 per person", de.display_price)
        # curator override runs verbatim
        de.custom_price = "$40 ($75/couple)"
        self.assertEqual(de.display_price, "$40 ($75/couple)")
        # a lone dash hides the price entirely
        de.custom_price = "-"
        self.assertEqual(de.display_price, "")
        html, _ = render_digest(issue, "#")
        self.assertNotIn("Participants must register", de.display_price)

    def test_custom_time_override_saves_and_renders(self):
        event = self._event("Evening Fights", day_offset=1, hour=19)
        issue = generate_digest_issue("bloomington-normal")
        de = issue.digest_events.get(event=event)
        self.assertEqual(de.display_time, "7pm")

        User.objects.create_superuser("timekeeper", "time@example.com", "pass12345")
        self.client.login(username="timekeeper", password="pass12345")
        page = self.client.get(f"/admin-dashboard/digests/{issue.pk}/")
        self.assertContains(page, f'/admin-dashboard/events/?event={event.pk}')
        self.assertContains(page, "Day-by-day (under its calendar date)")
        self.assertContains(page, "previewScrollY")
        self.assertContains(page, "scrollTo(0, previewScrollY)")
        response = self.client.post(
            f"/admin-dashboard/events/{event.pk}/action/",
            {
                "action": "save_copy", "save_copy": "1",
                f"event-{event.pk}-editorial_time": "Doors 6:00 PM; fights 7:00 PM",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        de.refresh_from_db()
        self.assertEqual(de.event.editorial_time, "Doors 6pm; fights 7pm")
        self.assertEqual(de.display_time, "Doors 6pm; fights 7pm")
        html, text = render_digest(issue, "#")
        self.assertIn("Doors 6pm; fights 7pm", html)
        self.assertIn("Doors 6pm; fights 7pm", text)

        de.event.editorial_time = "-"
        self.assertEqual(de.display_time, "")

    def test_email_date_range_includes_weekdays(self):
        self._event("Calendar Test", day_offset=1)
        issue = generate_digest_issue("bloomington-normal")
        html, _ = render_digest(issue, "#")
        expected = (
            f'{self.friday.strftime("%a")}, {self.friday.strftime("%b")} {self.friday.day}'
            f' &ndash; {self.sunday.strftime("%a")}, {self.sunday.strftime("%b")} {self.sunday.day}'
        )
        self.assertIn(expected, html)

    def test_display_title_truncates_unless_custom(self):
        from .models import DigestEvent

        long_title = (
            "Exhibit Opening: More Than a Game! A Community History of Baseball "
            "& Softball presented by BEER NUTS Brand Snacks & The Shirk Family"
        )
        event = self._event(long_title, day_offset=1)
        issue = generate_digest_issue("bloomington-normal")
        de = issue.digest_events.get(event=event)
        self.assertLessEqual(len(de.display_title), DigestEvent.TITLE_MAX_CHARS + 1)
        self.assertTrue(de.display_title.endswith("…"))
        de.custom_title = "More Than a Game! Baseball & Softball Exhibit Opening"
        self.assertEqual(de.display_title, de.custom_title)  # curator title verbatim
        short = self._event("Jazz Night", day_offset=1)
        de_short = issue.digest_events.model(digest_issue=issue, event=short, section="top_picks")
        self.assertEqual(de_short.display_title, "Jazz Night")  # short titles untouched

    def test_display_location_drops_core_city_keeps_others(self):
        from .models import DigestEvent

        local = self._event("Museum Day", day_offset=1, venue_name="McLean County Museum of History")
        away = self._event("Chicago Show", day_offset=1, city="Chicago", venue_name="Joy District")
        bare = self._event("Somewhere Fest", day_offset=1)  # city only, no venue
        issue = generate_digest_issue("bloomington-normal")

        de_local = issue.digest_events.get(event=local)
        self.assertEqual(de_local.display_location, "McLean County Museum of History")
        de_away = issue.digest_events.get(event=away)
        self.assertEqual(de_away.display_location, "Joy District, Chicago")
        de_bare = issue.digest_events.get(event=bare)
        self.assertEqual(de_bare.display_location, "Bloomington")
        de_local.custom_location = "The History Museum, downtown"
        self.assertEqual(de_local.display_location, "The History Museum, downtown")

    def test_pick_section_worth_the_drive(self):
        event = self._event("Peoria Fest", city="Peoria", categories=["festival"])
        self.assertEqual(pick_section(event), "worth_the_drive")

    def test_email_layout_days_default_and_looking_ahead(self):
        from .emails import email_layout

        self._event("Evening Show", day_offset=0, hour=20, categories=["music"], score=6)
        self._event("Morning Market", day_offset=0, hour=8, categories=["market"], score=6)
        mystery = self._event("Mystery Time Gala", day_offset=0, hour=0, categories=["music"], score=6)
        Event.objects.filter(pk=mystery.pk).update(time_is_known=False)
        self._event("Peoria Fest", day_offset=1, city="Peoria", categories=["festival"], score=6)
        self._event("Next week concert", day_offset=5, hour=19, score=12, categories=["music"])
        issue = generate_digest_issue("bloomington-normal")

        days, sections = email_layout(issue)
        # everything defaults to its day — no automatic category sections
        self.assertEqual([d["date"] for d in days], [self.friday, self.friday + timedelta(days=1)])
        self.assertIn(
            "Peoria Fest", [de.event.canonical_title for de in days[1]["events"]]
        )
        # only the automatic Looking Ahead section exists (no custom sections yet)
        self.assertEqual([g["key"] for g in sections], ["ahead"])
        self.assertEqual(
            [de.event.canonical_title for de in sections[0]["events"]], ["Next week concert"]
        )
        # within a day: chronological, unknown-time events last (midnight is
        # a storage artifact, not a real start time)
        self.assertEqual(
            [de.event.canonical_title for de in days[0]["events"]],
            ["Morning Market", "Evening Show", "Mystery Time Gala"],
        )

    def test_featured_pick_and_day_subheads(self):
        from .emails import DAY_SUBHEAD_THRESHOLD, email_layout

        star = self._event("Headline Act", day_offset=1, hour=19, score=40)
        self._event("Runner Up", day_offset=0, hour=19, score=20)
        for i in range(DAY_SUBHEAD_THRESHOLD + 4):
            self._event(f"Family Thing {i}", day_offset=i % 3, hour=9 + i % 10, categories=["family"], score=6)
        issue = generate_digest_issue("bloomington-normal")

        with self.settings(EMAIL_POSTAL_ADDRESS="(address pending PO Box)"):
            html, text = render_digest(issue, "https://example.com/unsub")
        # the strongest spine event is spotlighted and not repeated below
        self.assertIn("Pick of the week", html)
        self.assertEqual(html.count("Headline Act"), 1)
        self.assertIn("PICK OF THE WEEK", text)
        self.assertNotIn("Go make a weekend of it.", html)
        self.assertNotIn("Go make a weekend of it.", text)
        self.assertNotIn("address pending PO Box", html)
        self.assertNotIn("address pending PO Box", text)
        # spine day headers render for the weekend days
        self.assertIn(self.friday.strftime("%A, %B"), html)

        # pinning any event overrides the auto choice; only one pin at a time
        runner = issue.digest_events.get(event__canonical_title="Runner Up")
        User.objects.create_superuser("pinner", "p@example.com", "pass12345")
        self.client.login(username="pinner", password="pass12345")
        self.client.post(
            f"/admin-dashboard/digests/{issue.pk}/",
            {"action": "set_featured", "digest_event_id": runner.pk},
        )
        html, _ = render_digest(issue, "https://example.com/unsub")
        # the pinned event renders first (in the spotlight card at the top)
        self.assertLess(html.find("Runner Up"), html.find("Headline Act"))
        # unpin: falls back to the auto (highest-score) choice
        self.client.post(
            f"/admin-dashboard/digests/{issue.pk}/",
            {"action": "set_featured", "digest_event_id": runner.pk},
        )
        html, _ = render_digest(issue, "https://example.com/unsub")
        self.assertLess(html.find("Headline Act"), html.find("Runner Up"))

        # a curator section holding many events gets day sub-headers; the
        # spotlighted event is excluded from wherever it lives
        section = issue.custom_sections.create(title="Family stuff", position=0)
        issue.digest_events.filter(event__canonical_title__startswith="Family Thing").update(
            custom_section=section
        )
        days, sections = email_layout(issue)
        family = sections[0]
        self.assertTrue(all(c["date"] for c in family["chunks"]))
        self.assertGreater(len(family["chunks"]), 1)
        dates = [c["date"] for c in family["chunks"]]
        self.assertEqual(dates, sorted(dates))

    def test_custom_sections_create_place_delete(self):
        from .emails import email_layout

        event = self._event("Puzzle Palooza", day_offset=1, hour=15, categories=["family"])
        self._event("Jazz Night", day_offset=1, hour=19, categories=["music"])
        issue = generate_digest_issue("bloomington-normal")
        de = issue.digest_events.get(event=event)

        User.objects.create_superuser("curator2", "c2@example.com", "pass12345")
        self.client.login(username="curator2", password="pass12345")
        url = f"/admin-dashboard/digests/{issue.pk}/"

        # create a section for this issue
        self.client.post(url, {"action": "create_section", "title": "Rainy day plans"})
        section = issue.custom_sections.get()
        self.assertEqual(section.title, "Rainy day plans")
        # while still empty it must render as a drop target in the builder
        # (empty sections are only hidden from the email, not the builder)
        page = self.client.get(url).content.decode()
        self.assertIn(f'data-section="custom-{section.pk}"', page)

        # place an event in it — it leaves its day and renders under the section
        self.client.post(
            url,
            {"action": "set_placement", "digest_event_id": de.pk, "custom_section_id": section.pk},
        )
        days, sections = email_layout(issue)
        self.assertEqual(sections[0]["label"], "Rainy day plans")
        self.assertIsNone(sections[0]["meta"])  # curator sections have no badge
        self.assertIn("Puzzle Palooza", [d.event.canonical_title for d in sections[0]["events"]])
        # curator sections are day-grouped even with a single event
        self.assertTrue(all(c["date"] for c in sections[0]["chunks"]))
        day_titles = [d.event.canonical_title for day in days for d in day["events"]]
        self.assertNotIn("Puzzle Palooza", day_titles)
        html, _ = render_digest(issue, "#")
        self.assertIn("Rainy day plans", html)

        # empty placement returns the event to its day
        self.client.post(
            url, {"action": "set_placement", "digest_event_id": de.pk, "custom_section_id": ""}
        )
        de.refresh_from_db()
        self.assertIsNone(de.custom_section)

        # deleting a section drops its events back to their days
        self.client.post(
            url,
            {"action": "set_placement", "digest_event_id": de.pk, "custom_section_id": section.pk},
        )
        self.client.post(url, {"action": "delete_section", "section_id": section.pk})
        self.assertEqual(issue.custom_sections.count(), 0)
        days, sections = email_layout(issue)
        self.assertEqual(sections, [])
        self.assertIn(
            "Puzzle Palooza",
            [d.event.canonical_title for day in days for d in day["events"]],
        )

    def test_custom_section_rename(self):
        self._event("Spotlight", score=10)
        event = self._event("Evening concert", score=5)
        issue = generate_digest_issue(self.region.slug)
        section = issue.custom_sections.create(title="Music", intro_text="Local favorites", position=2)
        self.client.force_login(User.objects.create_user("section-editor", is_staff=True))
        url = f"/admin-dashboard/digests/{issue.pk}/"
        self.assertContains(self.client.get(url), f'id="section-name-{section.pk}"')
        response = self.client.post(url, {
            "action": "rename_section", "section_id": section.pk, "title": "  Live music & shows  ",
        })
        self.assertEqual(response.status_code, 302)
        section.refresh_from_db()
        self.assertEqual(section.title, "Live music & shows")
        self.assertEqual(section.intro_text, "Local favorites")
        self.assertEqual(section.position, 2)
        entry = issue.digest_events.get(event=event)
        entry.custom_section = section
        entry.save(update_fields=["custom_section"])
        self.assertContains(self.client.get(url), f'id="section-name-{section.pk}"')
        self.client.post(url, {
            "action": "rename_section", "section_id": section.pk, "title": "Concert picks",
        })
        html, text = render_digest(issue, "#")
        self.assertIn("Concert picks", html)
        self.assertIn("CONCERT PICKS", text)
        entry.refresh_from_db()
        self.assertEqual(entry.custom_section_id, section.pk)
        for title in ("", "   ", "x" * 101):
            self.client.post(url, {
                "action": "rename_section", "section_id": section.pk, "title": title,
            })
            section.refresh_from_db()
            self.assertEqual(section.title, "Concert picks")
        other = generate_digest_issue(self.region.slug)
        response = self.client.post(f"/admin-dashboard/digests/{other.pk}/", {
            "action": "rename_section", "section_id": section.pk, "title": "Wrong issue",
        })
        self.assertEqual(response.status_code, 404)
        section.refresh_from_db()
        self.assertEqual(section.title, "Concert picks")

    def test_section_intro_save_render_and_clear(self):
        self._event("Spotlight", score=10)
        event = self._event("Evening concert", score=5)
        issue = generate_digest_issue(self.region.slug)
        section = issue.custom_sections.create(title="Music this week")
        self.client.force_login(User.objects.create_user("intro-editor", is_staff=True))
        url = f"/admin-dashboard/digests/{issue.pk}/"
        self.assertContains(self.client.get(url), f'id="section-intro-{section.pk}"')
        intro = 'A week of music & friends.\nBring <friends>!'
        response = self.client.post(url, {
            "action": "set_section_intro", "section_id": section.pk,
            "intro_text": f"  {intro}  ",
        })
        self.assertEqual(response.status_code, 302)
        section.refresh_from_db()
        self.assertEqual(section.intro_text, intro)
        # Empty sections retain their intro in the editor but stay out of emails.
        self.assertContains(self.client.get(url), "A week of music &amp; friends.")
        self.assertNotIn(intro, render_digest(issue, "#")[1])
        issue.digest_events.filter(event=event).update(custom_section=section)
        self.assertContains(self.client.get(url), f'id="section-intro-{section.pk}"')
        for web_version in (False, True):
            html, text = render_digest(issue, "#", web_version=web_version)
            escaped = 'A week of music &amp; friends.<br>Bring &lt;friends&gt;!'
            self.assertIn(escaped, html)
            self.assertLess(html.index("Music this week</span>"), html.index(escaped))
            self.assertLess(html.index(escaped), html.index("Evening concert"))
            self.assertIn(f"== MUSIC THIS WEEK ==\n{intro}", text)
        self.client.post(url, {
            "action": "set_section_intro", "section_id": section.pk, "intro_text": "",
        })
        section.refresh_from_db()
        self.assertEqual(section.intro_text, "")
        self.assertNotIn("A week of music", render_digest(issue, "#")[0])

    def test_section_intro_cannot_update_another_issue(self):
        issue = generate_digest_issue(self.region.slug)
        other = generate_digest_issue(self.region.slug)
        section = other.custom_sections.create(title="Music", intro_text="Original")
        self.client.force_login(User.objects.create_user("scoped-editor", is_staff=True))
        response = self.client.post(f"/admin-dashboard/digests/{issue.pk}/", {
            "action": "set_section_intro", "section_id": section.pk, "intro_text": "Changed",
        })
        self.assertEqual(response.status_code, 404)
        section.refresh_from_db()
        self.assertEqual(section.intro_text, "Original")

    def test_removed_event_leaves_email_and_restore_returns_it(self):
        from .emails import email_layout

        event = self._event("Farmers Market", day_offset=1, hour=9, categories=["market"])
        self._event("Jazz Night", day_offset=1, hour=19, categories=["music"])
        issue = generate_digest_issue("bloomington-normal")
        de = issue.digest_events.get(event=event)

        User.objects.create_superuser("curator", "c@example.com", "pass12345")
        self.client.login(username="curator", password="pass12345")
        self.client.post(
            f"/admin-dashboard/digests/{issue.pk}/",
            {"action": "remove", "digest_event_id": de.pk},
        )
        titles = [d.event.canonical_title for day in email_layout(issue)[0] for d in day["events"]]
        self.assertNotIn("Farmers Market", titles)
        self.client.post(
            f"/admin-dashboard/digests/{issue.pk}/",
            {"action": "restore", "digest_event_id": de.pk},
        )
        titles = [d.event.canonical_title for day in email_layout(issue)[0] for d in day["events"]]
        self.assertIn("Farmers Market", titles)

    def test_section_days_stay_in_order_with_unknown_time_events(self):
        from .emails import email_layout

        self._event("Sat Timed Show", day_offset=1, hour=18, categories=["music"])
        untimed = self._event("Sat All-Day Fest", day_offset=1, hour=0, categories=["music"])
        Event.objects.filter(pk=untimed.pk).update(time_is_known=False)
        self._event("Sun Matinee", day_offset=2, hour=14, categories=["music"])
        issue = generate_digest_issue("bloomington-normal")
        section = issue.custom_sections.create(title="Music", position=0)
        issue.digest_events.update(custom_section=section)

        _, sections = email_layout(issue)
        chunks = sections[0]["chunks"]
        # one chunk per day, in order — the timeless Saturday event must not
        # split Saturday into a second run after Sunday
        self.assertEqual(len(chunks), 2)
        self.assertEqual([c["date"] for c in chunks], sorted(c["date"] for c in chunks))
        self.assertEqual(
            [de.event.canonical_title for de in chunks[0]["events"]],
            ["Sat Timed Show", "Sat All-Day Fest"],  # timed first within the day
        )

    def test_section_presets_quick_add_save_and_delete(self):
        from .models import SectionPreset

        self._event("Jazz Night", day_offset=1, hour=19, categories=["music"])
        issue = generate_digest_issue("bloomington-normal")
        User.objects.create_superuser("presets", "pr@example.com", "pass12345")
        self.client.login(username="presets", password="pass12345")
        url = f"/admin-dashboard/digests/{issue.pk}/"

        # starter presets are seeded and shown as quick-add chips
        self.assertTrue(SectionPreset.objects.filter(title="Music").exists())
        self.assertContains(self.client.get(url), "Quick add:")

        # clicking a chip creates a section with that title (same action)
        self.client.post(url, {"action": "create_section", "title": "Music"})
        self.assertTrue(issue.custom_sections.filter(title="Music").exists())
        # chip hides once the section exists on this issue
        self.assertNotContains(self.client.get(url), "+ Music")

        # creating with "save as quick-add" adds a reusable preset (no dupes)
        self.client.post(
            url, {"action": "create_section", "title": "Rooftop patios", "save_preset": "on"}
        )
        self.assertTrue(SectionPreset.objects.filter(title="Rooftop patios").exists())
        self.client.post(
            url, {"action": "create_section", "title": "rooftop PATIOS", "save_preset": "on"}
        )
        self.assertEqual(
            SectionPreset.objects.filter(title__iexact="rooftop patios").count(), 1
        )

        # deleting a preset removes the chip but not sections already created
        preset = SectionPreset.objects.get(title="Rooftop patios")
        self.client.post(url, {"action": "delete_preset", "preset_id": preset.pk})
        self.assertFalse(SectionPreset.objects.filter(title="Rooftop patios").exists())
        self.assertTrue(issue.custom_sections.filter(title="Rooftop patios").exists())

    def test_move_section_reorders_email(self):
        from .emails import email_layout

        first = self._event("Taco Crawl", day_offset=1, hour=17, categories=["food_drink"])
        second = self._event("Punk Show", day_offset=1, hour=21, categories=["music"])
        issue = generate_digest_issue("bloomington-normal")
        food = issue.custom_sections.create(title="Food", position=0)
        music = issue.custom_sections.create(title="Music", position=1)
        issue.digest_events.filter(event=first).update(custom_section=food)
        issue.digest_events.filter(event=second).update(custom_section=music)

        User.objects.create_superuser("orderer", "o@example.com", "pass12345")
        self.client.login(username="orderer", password="pass12345")
        url = f"/admin-dashboard/digests/{issue.pk}/"
        # the delete button lives in the same form as the hidden move action;
        # the submitted button must win — moving up must NOT delete
        self.client.post(
            url, {"action": "move_section", "section_id": music.pk, "direction": "up"}
        )
        _, sections = email_layout(issue)
        self.assertEqual([g["label"] for g in sections], ["Music", "Food"])
        # moving the top section up is a no-op, not an error
        self.client.post(
            url, {"action": "move_section", "section_id": music.pk, "direction": "up"}
        )
        _, sections = email_layout(issue)
        self.assertEqual([g["label"] for g in sections], ["Music", "Food"])
        self.assertEqual(issue.custom_sections.count(), 2)

    def test_public_issue_page_and_archive(self):
        self._event("Farmers Market", day_offset=1, hour=9, categories=["market"])
        issue = generate_digest_issue("bloomington-normal")
        path = issue.public_path

        # drafts are not public
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertNotContains(self.client.get("/issues/"), "Weekend of")

        issue.status = DigestIssue.Status.SENT
        issue.save(update_fields=["status"])
        page = self.client.get(path)
        self.assertEqual(page.status_code, 200)
        body = page.content.decode()
        self.assertIn("Farmers Market", body)
        # web version: no unsubscribe or view-in-browser, signup invite instead
        self.assertNotIn("Unsubscribe", body)
        self.assertNotIn("View in browser", body)
        self.assertIn("Get the digest", body)

        archive = self.client.get("/issues/")
        self.assertContains(archive, "Weekend of")
        self.assertContains(archive, path)

        # garbage dates 404 instead of erroring
        self.assertEqual(self.client.get("/issues/not-a-date/").status_code, 404)

    def test_email_version_links_to_browser_view(self):
        self._event("Farmers Market", day_offset=1, hour=9, categories=["market"])
        issue = generate_digest_issue("bloomington-normal")
        html, text = render_digest(issue, "https://example.com/unsub")
        self.assertIn("View in browser", html)
        self.assertIn(issue.public_path, html)
        self.assertIn("Unsubscribe", html)  # email keeps its footer
        self.assertIn(issue.public_path, text)

    def test_event_titles_are_underlined_links_without_details_cta(self):
        self._event("Farmers Market", day_offset=1, hour=9, categories=["market"])
        issue = generate_digest_issue("bloomington-normal")

        html, _ = render_digest(issue, "https://example.com/unsub")

        self.assertIn('text-decoration:underline', html)
        self.assertNotIn('Details&nbsp;', html)
        self.assertNotIn('>Details ', html)

    def test_thanks_page_links_latest_sent_issue(self):
        self._event("Farmers Market", day_offset=1, hour=9, categories=["market"])
        issue = generate_digest_issue("bloomington-normal")
        issue.status = DigestIssue.Status.SENT
        issue.save(update_fields=["status"])
        self.assertContains(self.client.get("/thanks/"), issue.public_path)

    def test_archive_page_frozen_at_send_until_deliberate_refresh(self):
        event = self._event("Farmers Market", day_offset=1, hour=9, categories=["market"])
        issue = generate_digest_issue("bloomington-normal")
        Subscriber.objects.create(region=self.region, email="a@example.com")
        send_digest(issue)
        issue.refresh_from_db()
        self.assertIn("Farmers Market", issue.rendered_html)

        # later edits (or redesigns) must NOT change the historical page...
        de = issue.digest_events.get(event=event)
        de.custom_title = "Renamed After Send"
        de.save(update_fields=["custom_title"])
        page = self.client.get(issue.public_path).content.decode()
        self.assertIn("Farmers Market", page)
        self.assertNotIn("Renamed After Send", page)

        # ...until the curator deliberately re-renders it (e.g. after a bug fix)
        User.objects.create_superuser("freezer", "f@example.com", "pass12345")
        self.client.login(username="freezer", password="pass12345")
        self.client.post(
            f"/admin-dashboard/digests/{issue.pk}/", {"action": "refresh_snapshot"}
        )
        page = self.client.get(issue.public_path).content.decode()
        self.assertIn("Renamed After Send", page)

    def test_send_digest_records_and_marks_sent(self):
        self._event("Farmers Market", day_offset=1, hour=9, categories=["market"])
        issue = generate_digest_issue("bloomington-normal")
        Subscriber.objects.create(region=self.region, email="a@example.com")
        Subscriber.objects.create(region=self.region, email="b@example.com")
        Subscriber.objects.create(region=self.region, email="gone@example.com", status="unsubscribed")

        sent, failed = send_digest(issue)
        self.assertEqual((sent, failed), (2, 0))
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(EmailSend.objects.filter(status="sent").count(), 2)
        issue.refresh_from_db()
        self.assertEqual(issue.status, "sent")
        self.assertIn("unsubscribe", mail.outbox[0].alternatives[0][0].lower())

    def test_retry_failed_only_and_preserves_publication(self):
        issue = generate_digest_issue("bloomington-normal")
        good = Subscriber.objects.create(region=self.region, email="good@example.com")
        bad = Subscriber.objects.create(region=self.region, email="bad@example.com")
        gone = Subscriber.objects.create(region=self.region, email="gone@example.com")
        with patch("curator.emails._send_one", side_effect=[None, RuntimeError("temporary"), RuntimeError("temporary")]):
            self.assertEqual(send_digest(issue), (1, 2))
        gone.unsubscribe()
        Subscriber.objects.create(region=self.region, email="new@example.com")
        # Multiple failed attempts must still yield one recipient.
        EmailSend.objects.create(digest_issue=issue, subscriber=bad, status="failed")
        EmailSend.objects.create(digest_issue=issue, subscriber=good, status="failed")
        self.assertEqual(list(failed_digest_subscribers(issue)), [bad])
        original = (issue.sent_at, issue.rendered_html)
        with patch("curator.emails._send_one", side_effect=RuntimeError("temporary")):
            self.assertEqual(retry_failed_digest(issue), (0, 1))
        with patch("curator.emails._send_one") as send:
            self.assertEqual(retry_failed_digest(issue), (1, 0))
            self.assertEqual(send.call_args.args[1], bad.email)
            self.assertEqual(retry_failed_digest(issue), (0, 0))
            send.assert_called_once()
        issue.refresh_from_db()
        bad.refresh_from_db()
        self.assertIsNotNone(bad.last_email_sent_at)
        self.assertEqual((issue.sent_at, issue.rendered_html), original)

    def test_retry_dashboard_action_and_count(self):
        issue = generate_digest_issue("bloomington-normal")
        subscriber = Subscriber.objects.create(region=self.region, email="failed@example.com")
        EmailSend.objects.create(digest_issue=issue, subscriber=subscriber, status="failed")
        url = f"/admin-dashboard/digests/{issue.pk}/"
        with patch("curator.emails._send_one") as send:
            self.assertEqual(self.client.post(url, {"action": "retry_failed"}).status_code, 302)
            send.assert_not_called()
        User.objects.create_superuser("retryadmin", "admin@example.com", "pass12345")
        self.client.login(username="retryadmin", password="pass12345")
        with self.assertRaises(ValueError):
            retry_failed_digest(issue)
        with patch("curator.emails._send_one") as send:
            self.client.post(url, {"action": "retry_failed"})
            send.assert_not_called()
        issue.status = DigestIssue.Status.SENT
        issue.save(update_fields=["status"])
        self.assertContains(self.client.get(url), "Retry failed sends (1)")
        with patch("curator.emails._send_one", side_effect=RuntimeError("temporary")):
            response = self.client.post(url, {"action": "retry_failed"}, follow=True)
            self.assertContains(response, "Retry complete: 0 sent, 1 failed.")
            self.assertContains(response, "Retry failed sends (1)")
        # Exercise the real renderer and Django mail backend through the route.
        response = self.client.post(url, {"action": "retry_failed"}, follow=True)
        self.assertContains(response, "Retry complete: 1 sent, 0 failed.")
        self.assertNotContains(response, "Retry failed sends (")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [subscriber.email])
        self.assertEqual(mail.outbox[0].subject, issue.subject_line)
        self.assertIn(subscriber.unsubscribe_token, mail.outbox[0].body)
        self.assertTrue(EmailSend.objects.filter(
            digest_issue=issue, subscriber=subscriber, status="sent"
        ).exists())
        self.client.post(url, {"action": "retry_failed"})
        self.assertEqual(len(mail.outbox), 1)

    def test_zero_backend_result_is_recorded_as_failure(self):
        issue = generate_digest_issue("bloomington-normal")
        Subscriber.objects.create(region=self.region, email="failed@example.com")
        with patch("curator.emails.EmailMultiAlternatives.send", return_value=0):
            self.assertEqual(send_digest(issue), (0, 1))
        self.assertEqual(failed_digest_subscribers(issue).count(), 1)


class AutomationPanelTests(TestCase):
    def test_humanize_cron(self):
        from .automations import humanize_cron

        daily = humanize_cron("0 9 * * *")
        self.assertIn("every day", daily)
        self.assertIn("09:00 UTC", daily)
        weekly = humanize_cron("0 11 * * 4")
        self.assertIn("every Thursday", weekly)
        self.assertIn("11:00 UTC", weekly)
        self.assertEqual(humanize_cron("bad input"), "cron: bad input (UTC)")

    def test_sources_show_automation_schedules(self):
        make_region()
        User.objects.create_superuser("admin", "admin@example.com", "pass12345")
        self.client.login(username="admin", password="pass12345")
        response = self.client.get("/admin-dashboard/sources/")
        self.assertContains(response, "Scheduled imports")
        self.assertContains(response, "Nightly event import")
        self.assertNotContains(response, "Thursday digest draft")

    def test_retired_digest_job_does_not_create_drafts(self):
        from io import StringIO
        from django.core.management import call_command

        make_region()
        output = StringIO()
        call_command("generate_digest", stdout=output)
        self.assertFalse(DigestIssue.objects.exists())
        self.assertIn("disabled", output.getvalue())

    def test_manual_digest_generation_still_creates_a_draft(self):
        make_region()
        user = User.objects.create_superuser("admin", "admin@example.com", "pass12345")
        self.client.force_login(user)

        response = self.client.post("/admin-dashboard/digests/")

        issue = DigestIssue.objects.get()
        self.assertEqual(issue.status, DigestIssue.Status.DRAFT)
        self.assertRedirects(response, f"/admin-dashboard/digests/{issue.pk}/")


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)
class DashboardAuthTests(TestCase):
    def test_subscriber_status_can_block_and_restore_without_reusing_confirmation_link(self):
        from .views import _request_confirmation

        region = make_region()
        subscriber = Subscriber.objects.create(
            region=region, email="bot@example.com", status=Subscriber.Status.PENDING
        )
        old_token = subscriber.confirmation_token
        self.client.force_login(User.objects.create_user("subscriber-editor", is_staff=True))
        url = f"/admin-dashboard/subscribers/{subscriber.pk}/status/"

        response = self.client.post(url, {"status": "blocked", "q": "bot", "page": "2"})
        self.assertRedirects(response, "/admin-dashboard/subscribers/?q=bot&page=2", fetch_redirect_response=False)
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, Subscriber.Status.BLOCKED)
        self.assertNotEqual(subscriber.confirmation_token, old_token)
        self.assertEqual(self.client.get("/admin-dashboard/subscribers/").context["counts"]["blocked"], 1)
        self.client.post(f"/confirm/{old_token}/")
        _request_confirmation(subscriber.email, "retry")
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, Subscriber.Status.BLOCKED)
        self.assertEqual(len(mail.outbox), 0)

        self.client.post(url, {"status": "active"})
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, Subscriber.Status.ACTIVE)
        self.assertIsNone(subscriber.unsubscribed_at)

    def test_subscriber_status_validates_input_and_sets_unsubscribe_date(self):
        region = make_region()
        subscriber = Subscriber.objects.create(region=region, email="person@example.com")
        url = f"/admin-dashboard/subscribers/{subscriber.pk}/status/"
        self.assertEqual(self.client.post(url, {"status": "blocked"}).status_code, 302)
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, Subscriber.Status.ACTIVE)

        self.client.force_login(User.objects.create_user("reader"))
        self.assertEqual(self.client.post(url, {"status": "blocked"}).status_code, 302)
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, Subscriber.Status.ACTIVE)

        self.client.force_login(User.objects.create_user("editor", is_staff=True))
        response = self.client.post(url, {"status": "made-up"}, follow=True)
        self.assertContains(response, "Choose a valid subscriber status")
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, Subscriber.Status.ACTIVE)

        self.client.post(url, {"status": "unsubscribed"})
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, Subscriber.Status.UNSUBSCRIBED)
        self.assertIsNotNone(subscriber.unsubscribed_at)
        self.client.post(url, {"status": "pending"})
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.status, Subscriber.Status.PENDING)
        self.assertIsNone(subscriber.unsubscribed_at)

    def test_subscriber_list_searches_email_and_shows_status_controls(self):
        region = make_region()
        bot = Subscriber.objects.create(region=region, email="suspected-bot@example.com")
        Subscriber.objects.create(region=region, email="reader@example.com")
        self.client.force_login(User.objects.create_user("search-editor", is_staff=True))

        response = self.client.get("/admin-dashboard/subscribers/?q=bot")
        self.assertContains(response, bot.email)
        self.assertContains(response, "/admin-dashboard/subscribers/bulk-status/")
        self.assertContains(response, f'value="{bot.pk}"')
        self.assertContains(response, "Block selected")
        self.assertContains(response, "Blocked")
        self.assertNotContains(response, "reader@example.com")
        self.assertEqual(response.context["counts"]["total"], 2)

    def test_bulk_block_handles_more_than_one_hundred_on_one_page(self):
        region = make_region()
        subscribers = Subscriber.objects.bulk_create([
            Subscriber(region=region, email=f"bot{i:03d}@example.com", status=Subscriber.Status.PENDING)
            for i in range(125)
        ])
        self.client.force_login(User.objects.create_user("bulk-editor", is_staff=True))
        page = self.client.get("/admin-dashboard/subscribers/?status=pending")
        self.assertEqual(page.context["recent"].paginator.num_pages, 1)
        self.assertContains(page, "All on page")
        self.assertContains(page, "bot124@example.com")

        selected = subscribers[:110]
        old_token = selected[0].confirmation_token
        response = self.client.post("/admin-dashboard/subscribers/bulk-status/", {
            "action": "block", "subscriber_ids": [s.pk for s in selected],
            "status_filter": "pending", "page": "1",
        })
        self.assertRedirects(
            response, "/admin-dashboard/subscribers/?page=1&status=pending#subscriber-list",
            fetch_redirect_response=False,
        )
        self.assertEqual(region.subscribers.filter(status=Subscriber.Status.BLOCKED).count(), 110)
        self.assertEqual(region.subscribers.filter(status=Subscriber.Status.PENDING).count(), 15)
        selected[0].refresh_from_db()
        self.assertNotEqual(selected[0].confirmation_token, old_token)

    def test_bulk_status_validates_selection_and_staff_access(self):
        region = make_region()
        first = Subscriber.objects.create(region=region, email="first@example.com")
        second = Subscriber.objects.create(region=region, email="second@example.com")
        other_region = Region.objects.create(name="Elsewhere", slug="elsewhere")
        foreign = Subscriber.objects.create(region=other_region, email="foreign@example.com")
        url = "/admin-dashboard/subscribers/bulk-status/"
        self.assertEqual(self.client.post(url, {"action": "block", "subscriber_ids": [first.pk]}).status_code, 302)
        first.refresh_from_db()
        self.assertEqual(first.status, Subscriber.Status.ACTIVE)

        self.client.force_login(User.objects.create_user("bulk-viewer"))
        self.client.post(url, {"action": "block", "subscriber_ids": [first.pk]})
        first.refresh_from_db()
        self.assertEqual(first.status, Subscriber.Status.ACTIVE)

        self.client.force_login(User.objects.create_user("bulk-editor", is_staff=True))
        for data in (
            {"action": "block"},
            {"action": "apply", "target_status": "invalid", "subscriber_ids": [first.pk]},
            {"action": "block", "subscriber_ids": [first.pk, foreign.pk]},
        ):
            self.client.post(url, data)
            first.refresh_from_db()
            self.assertEqual(first.status, Subscriber.Status.ACTIVE)

        self.client.post(url, {
            "action": "apply", "target_status": "unsubscribed",
            "subscriber_ids": [first.pk, second.pk],
        })
        first.refresh_from_db()
        second.refresh_from_db()
        foreign.refresh_from_db()
        self.assertEqual(first.status, Subscriber.Status.UNSUBSCRIBED)
        self.assertEqual(second.status, Subscriber.Status.UNSUBSCRIBED)
        self.assertIsNotNone(first.unsubscribed_at)
        self.assertEqual(foreign.status, Subscriber.Status.ACTIVE)

    def test_page_previews_are_staff_only_and_use_sample_data(self):
        region = make_region()
        Subscriber.objects.create(region=region, email="private@example.com")
        index = "/admin-dashboard/previews/"
        self.assertEqual(self.client.get(index).status_code, 302)
        self.assertEqual(self.client.get(index + "unsubscribe/").status_code, 302)
        self.client.force_login(User.objects.create_user("reviewer", is_staff=True))
        dashboard = self.client.get(index)
        self.assertContains(dashboard, "You’re in")
        self.assertContains(dashboard, "Confirmation email")
        for page, expected in (
            ("thanks", "You're in."),
            ("confirmation-email", "You're almost there!"),
            ("unsubscribe", "reader@example.com"),
            ("unsubscribed", "You're unsubscribed."),
            ("already-unsubscribed", "Already unsubscribed."),
        ):
            response = self.client.get(f"{index}{page}/")
            self.assertContains(response, expected)
            self.assertNotContains(response, "private@example.com")
            self.assertIn("form-action 'none'", response["Content-Security-Policy"])
        self.assertEqual(self.client.post(index + "unsubscribe/").status_code, 405)
        self.assertEqual(self.client.get(index + "unknown/").status_code, 404)
        self.assertEqual(Subscriber.objects.get().status, Subscriber.Status.ACTIVE)
        self.assertEqual(len(mail.outbox), 0)

    def test_send_one_records_real_delivery_and_skips_repeat(self):
        region = make_region()
        issue = generate_digest_issue(region.slug)
        subscriber = Subscriber.objects.create(region=region, email="one@example.com")
        Subscriber.objects.create(region=region, email="other@example.com")
        User.objects.create_superuser("admin", "admin@example.com", "pass12345")
        self.client.login(username="admin", password="pass12345")
        url = f"/admin-dashboard/digests/{issue.pk}/"

        self.client.post(url, {"action": "send_one", "recipient_email": "one@example.com"})
        subscriber.refresh_from_db()
        issue.refresh_from_db()
        self.assertIsNotNone(subscriber.last_email_sent_at)
        self.assertEqual(issue.status, DigestIssue.Status.SENT)
        self.assertEqual(issue.email_sends.filter(status="sent", subscriber=subscriber).count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(str(subscriber.unsubscribe_token), mail.outbox[0].body)

        self.client.post(url, {"action": "send_one", "recipient_email": "one@example.com"})
        self.assertEqual(len(mail.outbox), 1)

    def test_confirmation_test_sends_existing_template_without_subscribing(self):
        make_region()
        User.objects.create_superuser("admin", "admin@example.com", "pass12345")
        self.client.login(username="admin", password="pass12345")

        response = self.client.post("/admin-dashboard/subscribers/", {"test_email": "preview@example.com"}, follow=True)

        self.assertContains(response, "Confirmation test email sent to preview@example.com")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["preview@example.com"])
        self.assertIn("test-token", mail.outbox[0].body)
        self.assertIn("test-token", mail.outbox[0].alternatives[0][0])
        self.assertContains(self.client.get("/confirm/test-token/"), "Test preview")
        self.assertRedirects(self.client.post("/confirm/test-token/"), "/thanks/")
        self.assertEqual(Subscriber.objects.count(), 0)

    def test_confirmation_test_defaults_to_admin_and_rejects_invalid_address(self):
        make_region()
        User.objects.create_superuser("admin", "admin@example.com", "pass12345")
        self.client.login(username="admin", password="pass12345")

        self.client.post("/admin-dashboard/subscribers/", {})
        self.assertEqual(mail.outbox[0].to, ["admin@example.com"])
        response = self.client.post("/admin-dashboard/subscribers/", {"test_email": "not-an-email"}, follow=True)
        self.assertContains(response, "Enter a valid email address")
        self.assertEqual(len(mail.outbox), 1)

    def test_dashboard_requires_staff(self):
        make_region()
        response = self.client.get("/admin-dashboard/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_events_sorting_and_count(self):
        region = make_region()
        base = timezone.now() + timedelta(days=2)
        low = Event.objects.create(
            region=region, canonical_title="Low Score", starts_at=base,
            quality_score=2, source_url="https://x.com/a", city="Normal",
        )
        high = Event.objects.create(
            region=region, canonical_title="High Score", starts_at=base + timedelta(hours=1),
            quality_score=15, source_url="https://x.com/b", city="Bloomington",
        )
        User.objects.create_superuser("admin2", "a2@example.com", "pass12345")
        self.client.login(username="admin2", password="pass12345")

        response = self.client.get("/admin-dashboard/events/?status=&filter=&sort=score&dir=desc")
        events = list(response.context["page"])
        self.assertEqual([e.pk for e in events], [high.pk, low.pk])
        self.assertEqual(response.context["result_count"], 2)

        response = self.client.get("/admin-dashboard/events/?status=&filter=&sort=score&dir=asc")
        events = list(response.context["page"])
        self.assertEqual([e.pk for e in events], [low.pk, high.pk])

        response = self.client.get("/admin-dashboard/events/?sort=evil_column")
        self.assertEqual(response.status_code, 200)  # bad sort keys fall back safely

    def test_event_queue_panel_and_ajax_review(self):
        region = make_region()
        friday, _ = upcoming_weekend(region.timezone)
        event = Event.objects.create(
            region=region,
            canonical_title="Library concert",
            starts_at=timezone.make_aware(datetime.combine(friday, time(18, 0))),
            status=Event.Status.NEEDS_REVIEW,
            description="Concert details from the source.",
        )
        user = User.objects.create_superuser("reviewer", "reviewer@example.com", "pass12345")
        self.client.force_login(user)

        queue = self.client.get("/admin-dashboard/events/")
        self.assertContains(queue, "Library concert")
        self.assertEqual(queue.context["current"]["q"], "")
        self.assertNotContains(queue, "Review queue")
        self.assertNotContains(queue, 'name="source"')
        self.assertNotContains(queue, "Add Quick Event")
        next_event = Event.objects.create(
            region=region, canonical_title="Next review", starts_at=event.starts_at + timedelta(hours=1),
            status=Event.Status.NEEDS_REVIEW,
        )
        selected_queue = self.client.get(f"/admin-dashboard/events/?selected={next_event.pk}")
        self.assertEqual(selected_queue.context["selected_event"].pk, next_event.pk)
        panel = self.client.get(f"/admin-dashboard/events/{event.pk}/panel/")
        self.assertContains(panel, "Newsletter copy")
        self.assertContains(panel, "Concert details from the source.")

        response = self.client.post(
            f"/admin-dashboard/events/{event.pk}/action/",
            {"action": "approve"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.json()["status"], Event.Status.APPROVED)
        event.refresh_from_db()
        self.assertTrue(event.approved_for_digest)

    def test_event_review_shows_newsletter_fields_and_approves_with_csrf(self):
        region = make_region()
        friday, _ = upcoming_weekend(region.timezone)
        event = Event.objects.create(
            region=region,
            canonical_title="Source concert",
            editorial_title="Friday night concert",
            starts_at=timezone.make_aware(datetime.combine(friday, time(18, 0))),
            editorial_time="6–8pm",
            venue_name="The Venue",
            editorial_location="Downtown stage",
            editorial_price="Free",
            description="Imported source description.",
            editorial_description="The edited newsletter description.",
            status=Event.Status.NEEDS_REVIEW,
        )
        user = User.objects.create_superuser("csrf-reviewer", "csrf@example.com", "pass12345")
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        queue = client.get("/admin-dashboard/events/")
        panel = client.get(f"/admin-dashboard/events/{event.pk}/panel/")
        for response in (queue, panel):
            for expected in (
                "From the source", "Newsletter copy", "Shorten with AI",
                "Approve &amp; save", "Friday night concert", "6-8pm",
                "Downtown stage", "Free", "The edited newsletter description.",
            ):
                self.assertContains(response, expected)

        response = client.post(
            f"/admin-dashboard/events/{event.pk}/action/",
            {"action": "approve", "csrfmiddlewaretoken": client.cookies["csrftoken"].value},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], Event.Status.APPROVED)

        event.status = Event.Status.NEEDS_REVIEW
        event.approved_for_digest = False
        event.save(update_fields=["status", "approved_for_digest"])
        return_path = "/admin-dashboard/events/?status=needs_review&filter=this_weekend"
        response = client.post(
            f"/admin-dashboard/events/{event.pk}/action/",
            {"action": "approve", "next": return_path,
             "csrfmiddlewaretoken": client.cookies["csrftoken"].value},
        )
        self.assertRedirects(response, return_path, fetch_redirect_response=False)
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.APPROVED)
        self.assertTrue(event.approved_for_digest)

    def test_approve_and_save_copy_is_atomic(self):
        region = make_region()
        event = Event.objects.create(
            region=region, canonical_title="Source title", starts_at=timezone.now(),
            description="Source description", status=Event.Status.NEEDS_REVIEW,
        )
        self.client.force_login(User.objects.create_user("review-editor", is_staff=True))
        url = f"/admin-dashboard/events/{event.pk}/action/"
        prefix = f"event-{event.pk}-"
        response = self.client.post(url, {
            "action": "approve", "save_copy": "1",
            prefix + "editorial_title": "Newsletter title",
            prefix + "editorial_description": "Shortened description",
        })
        self.assertRedirects(response, "/admin-dashboard/events/", fetch_redirect_response=False)
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.APPROVED)
        self.assertTrue(event.approved_for_digest)
        self.assertEqual(event.editorial_title, "Newsletter title")
        self.assertEqual(event.editorial_description, "Shortened description")

        event.status = Event.Status.NEEDS_REVIEW
        event.approved_for_digest = False
        event.save(update_fields=["status", "approved_for_digest"])
        response = self.client.post(url, {
            "action": "approve", "save_copy": "1",
            prefix + "editorial_title": "x" * 301,
        })
        self.assertRedirects(response, "/admin-dashboard/events/", fetch_redirect_response=False)
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.NEEDS_REVIEW)
        self.assertFalse(event.approved_for_digest)
        self.assertEqual(event.editorial_title, "Newsletter title")

    def test_save_copy_keeps_status_and_opens_event_outside_review_queue(self):
        region = make_region()
        event = Event.objects.create(
            region=region, canonical_title="Past event", starts_at=timezone.now() - timedelta(days=30),
            description="Source description", status=Event.Status.REJECTED,
        )
        self.client.force_login(User.objects.create_user("copy-editor", is_staff=True))
        focused_url = f"/admin-dashboard/events/?event={event.pk}"
        page = self.client.get(focused_url)
        self.assertEqual(page.context["selected_event"].pk, event.pk)
        self.assertContains(page, "Save copy")
        self.assertNotContains(page, "Copy desk")
        self.assertRedirects(self.client.get(f"/admin-dashboard/copy-desk/?event={event.pk}"), focused_url)

        response = self.client.post(f"/admin-dashboard/events/{event.pk}/action/", {
            "action": "save_copy", "save_copy": "1",
            f"event-{event.pk}-editorial_title": "Better title",
            f"event-{event.pk}-editorial_description": "Short copy.",
        }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], Event.Status.REJECTED)
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.REJECTED)
        self.assertFalse(event.approved_for_digest)
        self.assertEqual(event.editorial_title, "Better title")
        self.assertEqual(event.editorial_description, "Short copy.")
        self.assertEqual(list(response.wsgi_request._messages), [])

    def test_review_editor_prefills_source_without_freezing_unchanged_copy(self):
        region = make_region()
        event = Event.objects.create(
            region=region, canonical_title="Source title",
            starts_at=timezone.make_aware(datetime(2026, 12, 4, 18, 0)),
            venue_name="Town Hall", city="Bloomington", price_text="Free",
            description="Source description", status=Event.Status.NEEDS_REVIEW,
        )
        self.client.force_login(User.objects.create_user("source-reviewer", is_staff=True))
        panel = self.client.get(f"/admin-dashboard/events/{event.pk}/panel/")
        form = panel.context["copy_form"]
        source_values = {
            "editorial_title": "Source title",
            "editorial_time": "6pm",
            "editorial_location": "Town Hall, Bloomington",
            "editorial_price": "Free",
            "editorial_description": "Source description",
        }
        for field, value in source_values.items():
            self.assertEqual(form.initial[field], value)
        self.assertContains(panel, 'value="Source title"')
        self.assertContains(panel, 'value="Town Hall, Bloomington"')
        self.assertContains(panel, "Source description</textarea>")

        prefix = f"event-{event.pk}-"
        response = self.client.post(f"/admin-dashboard/events/{event.pk}/action/", {
            "action": "approve", "save_copy": "1",
            **{prefix + field: value for field, value in source_values.items()},
        })
        self.assertEqual(response.status_code, 302)
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.APPROVED)
        for field in source_values:
            self.assertEqual(getattr(event, field), "")

        event.canonical_title = "Updated source title"
        event.description = "Updated source description"
        event.save(update_fields=["canonical_title", "description"])
        panel = self.client.get(f"/admin-dashboard/events/{event.pk}/panel/")
        self.assertEqual(panel.context["copy_form"].initial["editorial_title"], "Updated source title")
        self.assertEqual(panel.context["copy_form"].initial["editorial_description"], "Updated source description")

        long_price = "Source price details " * 7
        event.price_text = long_price
        event.save(update_fields=["price_text"])
        panel = self.client.get(f"/admin-dashboard/events/{event.pk}/panel/")
        self.assertEqual(panel.context["copy_form"].initial["editorial_price"], long_price.strip())
        form_values = {
            prefix + field: panel.context["copy_form"].initial[field]
            for field in source_values
        }
        self.client.post(f"/admin-dashboard/events/{event.pk}/action/", {
            "action": "approve", "save_copy": "1", **form_values,
        })
        event.refresh_from_db()
        self.assertEqual(event.editorial_price, "")

    def test_inline_review_actions_return_json_without_top_messages(self):
        region = make_region()
        event = Event.objects.create(
            region=region, canonical_title="Inline review", starts_at=timezone.now(),
            status=Event.Status.NEEDS_REVIEW,
        )
        self.client.force_login(User.objects.create_user("inline-reviewer", is_staff=True))
        url = f"/admin-dashboard/events/{event.pk}/action/"
        prefix = f"event-{event.pk}-"
        response = self.client.post(url, {
            "action": "approve", "save_copy": "1",
            prefix + "editorial_description": "Edited newsletter copy.",
        }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], Event.Status.APPROVED)
        self.assertEqual(list(response.wsgi_request._messages), [])
        event.refresh_from_db()
        self.assertEqual(event.editorial_description, "Edited newsletter copy.")

        response = self.client.post(url, {"action": "reject"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], Event.Status.REJECTED)
        self.assertEqual(list(response.wsgi_request._messages), [])

        event.status = Event.Status.NEEDS_REVIEW
        event.save(update_fields=["status"])
        response = self.client.post(url, {
            "action": "approve", "save_copy": "1",
            prefix + "editorial_title": "x" * 301,
        }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())
        event.refresh_from_db()
        self.assertEqual(event.status, Event.Status.NEEDS_REVIEW)

    def test_staff_can_load_dashboard(self):
        make_region()
        User.objects.create_superuser("admin", "admin@example.com", "pass12345")
        self.client.login(username="admin", password="pass12345")
        self.assertRedirects(self.client.get("/admin-dashboard/"), "/admin-dashboard/events/")
        for url in ("/admin-dashboard/sources/", "/admin-dashboard/events/",
                    "/admin-dashboard/digests/", "/admin-dashboard/subscribers/", "/admin-dashboard/import-runs/"):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertRedirects(self.client.get("/admin-dashboard/copy-desk/"),
                             "/admin-dashboard/events/?status=approved&filter=this_weekend")

    def test_sources_show_attempt_trigger_and_recovery(self):
        region = make_region()
        source = make_source(region)
        source.last_success_at = timezone.now()
        source.last_error_at = source.last_success_at - timedelta(minutes=2)
        ImportRun.objects.create(
            source=source, status="failed", trigger="scheduled", started_at=source.last_error_at,
        )
        ImportRun.objects.create(
            source=source, status="success", trigger="manual", started_at=source.last_success_at,
        )
        source.save(update_fields=["last_error_at", "last_success_at"])
        User.objects.create_superuser("source-admin", "source@example.com", "pass12345")
        self.client.login(username="source-admin", password="pass12345")

        response = self.client.get("/admin-dashboard/sources/")

        self.assertContains(response, "recovered")
        self.assertContains(response, "manual")

    @patch("curator.dashboard_views.import_source")
    def test_run_import_records_manual_trigger(self, import_source_mock):
        region = make_region()
        source = make_source(region)
        import_source_mock.return_value = Mock(
            status="success",
            events_found_count=3,
            events_created_count=1,
            events_updated_count=2,
            events_rejected_count=0,
            error_message="",
        )
        User.objects.create_superuser("runner", "runner@example.com", "pass12345")
        self.client.login(username="runner", password="pass12345")

        response = self.client.post(f"/admin-dashboard/sources/{source.pk}/run/")

        self.assertEqual(response.status_code, 302)
        import_source_mock.assert_called_once_with(source, trigger=ImportRun.Trigger.MANUAL)


class AIShorteningTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser("ai-editor", "ai@example.com", "pass12345")
        self.url = "/admin-dashboard/ai/shorten-description/"

    def test_endpoint_requires_staff(self):
        response = self.client.post(self.url, {"description": "A long event description."})
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_rejects_empty_and_oversized_descriptions(self):
        self.client.login(username="ai-editor", password="pass12345")
        self.assertEqual(self.client.post(self.url, {"description": ""}).status_code, 400)
        self.assertEqual(
            self.client.post(self.url, {"description": "x" * 20_001}).status_code,
            400,
        )

    @patch("curator.dashboard_views.shorten_event_description")
    def test_returns_only_a_blurb_from_the_editor_description(self, shorten):
        shorten.return_value = "Watch a hockey game, then stay to skate with the players."
        self.client.login(username="ai-editor", password="pass12345")

        response = self.client.post(
            self.url,
            {
                "description": "The hockey game includes a postgame skate with the players.",
                "source_description": "Bags are subject to search at the venue.",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"description": shorten.return_value})
        shorten.assert_called_once_with("The hockey game includes a postgame skate with the players.")

    def test_focused_event_renders_source_and_ai_shortening_control(self):
        region = make_region()
        event = Event.objects.create(
            region=region,
            canonical_title="Downtown Festival",
            description="A much longer source description.",
            starts_at=timezone.now() + timedelta(days=2),
            city="Bloomington",
            source_url="https://example.com/festival",
        )
        self.client.login(username="ai-editor", password="pass12345")

        response = self.client.get(f"/admin-dashboard/events/?event={event.pk}")

        self.assertContains(response, "Shorten with AI")
        self.assertContains(response, f'data-source="#id_event-{event.pk}-editorial_description"')
        self.assertNotContains(response, 'data-source=".js-ai-source"')
        self.assertContains(response, 'data-fallback-source=".js-ai-source"')
        self.assertContains(response, '<span class="js-ai-source">A much longer source description.</span>', html=True)
        self.assertContains(response, "A much longer source description.")
        self.assertContains(response, "Newsletter copy")
        self.assertContains(response, f'/admin-dashboard/events/{event.pk}/')
        self.assertContains(response, "Details")
        self.assertContains(response, "data-ai-scope")
        self.assertContains(response, 'button.closest("[data-ai-scope]")')

        event.description = ""
        event.save()
        response = self.client.get(f"/admin-dashboard/events/?event={event.pk}")
        self.assertContains(response, "No source description.")
        self.assertNotContains(response, '<span class="js-ai-source">')

    def test_copy_desk_saves_durable_newsletter_copy(self):
        region = make_region()
        event = Event.objects.create(
            region=region,
            canonical_title="Downtown Festival",
            description="Long source copy.",
            starts_at=timezone.now() + timedelta(days=2),
            source_url="https://example.com/festival",
        )
        self.client.login(username="ai-editor", password="pass12345")
        response = self.client.post(
            "/admin-dashboard/copy-desk/",
            {
                "event_id": event.pk,
                f"event-{event.pk}-editorial_description": "Concise newsletter copy.",
                f"event-{event.pk}-editorial_price": "Free",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        event.refresh_from_db()
        self.assertEqual(event.editorial_description, "Concise newsletter copy.")
        self.assertEqual(event.editorial_price, "Free")
        self.assertEqual(event.description, "Long source copy.")
        self.assertEqual(response.json(), {"saved": True, "has_editorial_copy": True, "editorial_time": ""})

        response = self.client.post(
            "/admin-dashboard/copy-desk/",
            {"event_id": event.pk},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"saved": True, "has_editorial_copy": False, "editorial_time": ""})
        event.refresh_from_db()
        self.assertFalse(event.has_editorial_copy)
        self.assertEqual(event.description, "Long source copy.")

    def test_copy_desk_fills_missing_event_description_on_save(self):
        region = make_region()
        self.client.force_login(self.user)
        for description in ("", " \n "):
            for ajax in (False, True):
                with self.subTest(description=description, ajax=ajax):
                    event = Event.objects.create(
                        region=region,
                        canonical_title="Downtown Festival",
                        description=description,
                        starts_at=timezone.now() + timedelta(days=2),
                    )
                    response = self.client.post(
                        "/admin-dashboard/copy-desk/",
                        {
                            "event_id": event.pk,
                            f"event-{event.pk}-editorial_description": "Reviewed AI copy.",
                        },
                        **({"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"} if ajax else {}),
                    )
                    self.assertEqual(response.status_code, 200 if ajax else 302)
                    event.refresh_from_db()
                    self.assertEqual(event.description, "Reviewed AI copy.")
                    self.assertEqual(event.editorial_description, "Reviewed AI copy.")

    @override_settings(
        OPENAI_API_KEY="test-key",
        OPENAI_EVENT_SHORTEN_MODEL="gpt-6.1-terra",
        OPENAI_EVENT_SHORTEN_INSTRUCTIONS="Write concise copy.",
        OPENAI_TIMEOUT_SECONDS=12,
    )
    @patch("curator.ai.requests.post")
    def test_openai_request_is_server_side_and_reads_response_text(self, post):
        draft = "A crisp newsletter description."
        post.return_value.json.return_value = {
            "output": [
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": draft}
                    ],
                }
            ]
        }

        result = shorten_event_description("Long promotional source copy.")

        self.assertEqual(result, draft)
        request = post.call_args
        self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(request.kwargs["json"]["model"], "gpt-6.1-terra")
        self.assertEqual(request.kwargs["json"]["reasoning"], {"effort": "none"})
        self.assertEqual(request.kwargs["json"]["input"], "Long promotional source copy.")
        self.assertTrue(request.kwargs["json"]["instructions"].startswith("Write concise copy."))
        self.assertNotIn("text", request.kwargs["json"])
        self.assertFalse(request.kwargs["json"]["store"])
        self.assertEqual(request.kwargs["timeout"], 12)

    @override_settings(OPENAI_API_KEY="test-key")
    @patch("curator.ai.requests.post")
    def test_missing_or_incomplete_ai_drafts_are_rejected(self, post):
        self.client.force_login(self.user)
        for payload in ({"output_text": ""}, {"status": "incomplete", "output_text": "An unfinished draft"}):
            with self.subTest(payload=payload), self.assertLogs("curator.ai", level="WARNING"):
                post.return_value.json.return_value = payload
                response = self.client.post(self.url, {"description": "Long event description."})
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {"error": "OpenAI returned an unreadable draft. Try again."})

    @override_settings(OPENAI_API_KEY="test-key")
    @patch("curator.ai.requests.post")
    def test_openai_errors_report_the_cause_without_exposing_the_response_body(self, post):
        self.client.force_login(self.user)
        for status, hint in ((401, "OPENAI_API_KEY"), (403, "permissions"),
                             (404, "OPENAI_EVENT_SHORTEN_MODEL"), (429, "billing")):
            with self.subTest(status=status):
                upstream = requests.Response()
                upstream.status_code = status
                upstream.headers["x-request-id"] = "req_test"
                upstream._content = b'{"error":{"message":"A private upstream message"}}'
                post.return_value = upstream
                with self.assertLogs("curator.ai", level="WARNING") as logs:
                    response = self.client.post(self.url, {"description": "Event details."})
                self.assertEqual(response.status_code, 503)
                self.assertIn(hint, response.json()["error"])
                self.assertIn(f"HTTP {status} (request ID: req_test)", logs.output[0])
                self.assertNotIn("A private upstream message", response.json()["error"])
                self.assertNotIn("A private upstream message", logs.output[0])


class ManualEventTests(TestCase):
    def setUp(self):
        self.region = make_region()
        self.user = User.objects.create_user(username="manual-editor", is_staff=True)
        self.client.force_login(self.user)
        self.url = "/admin-dashboard/events/new/"
        self.data = {
            "canonical_title": "Neighborhood picnic", "start_date": "2030-07-12",
            "status": "approved",
        }

    def test_create_without_source_or_known_time(self):
        response = self.client.post(self.url, self.data)
        event = Event.objects.get()
        self.assertRedirects(response, f"/admin-dashboard/events/{event.pk}/")
        self.assertEqual(event.region, self.region)
        self.assertIsNone(event.primary_source)
        self.assertEqual(event.source_url, "")
        self.assertFalse(event.time_is_known)
        self.assertTrue(event.approved_for_digest)
        self.assertEqual(timezone.localtime(event.starts_at, CT).date(), date(2030, 7, 12))
        self.assertTrue(event.duplicate_group_key)

    def test_time_uses_region_timezone_and_enters_digest(self):
        self.region.timezone = "America/New_York"
        self.region.save()
        response = self.client.post(self.url, {
            **self.data, "start_time": "18:30", "venue_name": "Community park",
            "description": "Bring a picnic and join neighbors for an evening in the park.",
            "price_text": "Free", "categories": ["community", "free"],
        })
        self.assertEqual(response.status_code, 302)
        event = Event.objects.get()
        self.assertEqual(event.starts_at.hour, 22)
        self.assertTrue(event.time_is_known)
        self.assertEqual(event.timezone, "America/New_York")
        issue = generate_digest_issue(self.region.slug, start_date=date(2030, 7, 12))
        self.assertTrue(issue.digest_events.filter(event=event).exists())

    def test_save_for_review(self):
        self.client.post(self.url, {**self.data, "status": "needs_review"})
        self.assertFalse(Event.objects.get().approved_for_digest)

    def test_invalid_submission_preserves_values(self):
        for changes, field in [
            ({"canonical_title": ""}, "canonical_title"),
            ({"start_date": ""}, "start_date"),
            ({"ends_at": "2030-07-11T12:00"}, "ends_at"),
            ({"source_url": "invalid"}, "source_url"),
            ({"status": "rejected"}, "status"),
        ]:
            with self.subTest(field=field):
                response = self.client.post(self.url, {**self.data, **changes})
                self.assertEqual(response.status_code, 200)
                self.assertIn(field, response.context["form"].errors)
        self.assertFalse(Event.objects.exists())

    def test_form_and_entry_point(self):
        form_page = self.client.get(self.url)
        self.assertContains(form_page, "Create event")
        self.assertContains(form_page, "More details")
        self.assertContains(form_page, 'name="categories"')
        self.assertContains(self.client.get("/admin-dashboard/events/"), self.url)
        self.assertFalse(Event.objects.exists())

    def test_staff_required(self):
        self.client.logout()
        self.assertEqual(self.client.post(self.url, self.data).status_code, 302)
        self.user.is_staff = False
        self.user.save()
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(self.url, self.data).status_code, 302)
        self.assertFalse(Event.objects.exists())

class QuickEventTests(TestCase):
    def setUp(self):
        self.region = make_region()
        self.user = User.objects.create_user(username="quick-editor", is_staff=True)
        self.client.force_login(self.user)
        self.url = "/admin-dashboard/events/new/quick/"
        self.data = {
            "start_date": "2030-07-12",
            "editorial_title": "Neighborhood picnic",
            "editorial_time": "Saturday, 6–8 PM",
            "editorial_location": "Community park",
            "editorial_price": "Free",
            "source_url": "https://example.com/neighborhood-picnic",
            "editorial_description": "Bring a picnic and meet your neighbors.",
        }

    def test_form_contains_newsletter_fields_and_ai_control(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Shorten with AI")
        self.assertContains(response, 'data-source="#id_editorial_description"')
        self.assertContains(response, 'data-target="#id_editorial_description"')
        self.assertNotContains(self.client.get("/admin-dashboard/events/"), "Add Quick Event")

    def test_creates_regular_approved_event_from_copy(self):
        response = self.client.post(self.url, self.data)
        event = Event.objects.get()
        self.assertRedirects(response, f"/admin-dashboard/events/{event.pk}/")
        self.assertEqual(event.region, self.region)
        self.assertEqual(event.status, Event.Status.APPROVED)
        self.assertTrue(event.approved_for_digest)
        self.assertFalse(event.time_is_known)
        self.assertEqual(timezone.localtime(event.starts_at, CT).date(), date(2030, 7, 12))
        self.assertEqual(event.canonical_title, self.data["editorial_title"])
        self.assertEqual(event.description, self.data["editorial_description"])
        self.assertEqual(event.venue_name, self.data["editorial_location"])
        self.assertEqual(event.price_text, self.data["editorial_price"])
        self.assertEqual(event.editorial_time, "Saturday, 6-8pm")
        self.assertEqual(event.source_url, self.data["source_url"])
        self.assertContains(self.client.get(response.url), "Saturday, 6-8pm")

    def test_create_and_add_another_returns_to_quick_form(self):
        response = self.client.post(self.url, {**self.data, "after_create": "another"})
        self.assertRedirects(response, self.url)
        self.assertEqual(Event.objects.count(), 1)

    def test_required_fields_and_staff_access(self):
        response = self.client.post(self.url, {**self.data, "editorial_title": ""})
        self.assertIn("editorial_title", response.context["form"].errors)
        response = self.client.post(self.url, {**self.data, "start_date": ""})
        self.assertIn("start_date", response.context["form"].errors)
        self.assertFalse(Event.objects.exists())
        self.client.logout()
        self.assertEqual(self.client.post(self.url, self.data).status_code, 302)
        self.assertFalse(Event.objects.exists())
