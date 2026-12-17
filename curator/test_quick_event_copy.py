from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from .models import Event, Region


class QuickEventCopyTests(TestCase):
    def setUp(self):
        self.region = Region.objects.create(name='Local', slug='bloomington-normal', timezone='America/Chicago')
        self.user = User.objects.create_user('copy-editor', is_staff=True)
        self.client.force_login(self.user)
        self.url = '/admin-dashboard/events/new/quick/choices/'

    def event(self, **kwargs):
        return Event.objects.create(**{
            'region': self.region, 'canonical_title': 'Original event',
            'starts_at': timezone.now() - timedelta(days=1), **kwargs,
        })

    def test_staff_get_only(self):
        self.assertEqual(self.client.post(self.url).status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.user.is_staff = False
        self.user.save()
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_copy_and_create_keeps_original(self):
        original = self.event(editorial_title='Newsletter title', editorial_description='Edited description',
                              editorial_time='Evening', editorial_location='Park', editorial_price='Free',
                              source_url='https://example.com/event')
        fields = self.client.get(self.url).json()['events'][0]['fields']
        self.assertEqual(fields['editorial_title'], 'Newsletter title')
        self.assertEqual(fields['editorial_description'], 'Edited description')
        self.assertEqual(fields['editorial_time'], 'Evening')
        self.assertEqual(fields['editorial_location'], 'Park')
        self.assertEqual(fields['editorial_price'], 'Free')
        self.assertEqual(fields['source_url'], original.source_url)
        self.assertEqual(Event.objects.count(), 1)
        fields['start_date'] = (timezone.localdate() + timedelta(days=7)).isoformat()
        self.assertEqual(self.client.post('/admin-dashboard/events/new/quick/', fields).status_code, 302)
        self.assertEqual(Event.objects.count(), 2)
        original.refresh_from_db()
        self.assertEqual(original.canonical_title, 'Original event')
        self.assertEqual(original.status, Event.Status.NEEDS_REVIEW)
        quick_event = Event.objects.exclude(pk=original.pk).get()
        self.assertEqual(quick_event.status, Event.Status.APPROVED)
        copied = self.client.get(self.url).json()['events']
        self.assertEqual([event['id'] for event in copied], [quick_event.pk, original.pk])

    def test_week_local_boundaries_and_filters(self):
        ct = ZoneInfo('America/Chicago')
        start = datetime(2026, 10, 19, tzinfo=ct)
        self.event(starts_at=start - timedelta(seconds=1))
        last = self.event(starts_at=start + timedelta(days=7, seconds=-1))
        wanted = self.event(starts_at=start, status=Event.Status.APPROVED, editorial_title='Autumn fair')
        self.event(starts_at=start + timedelta(days=7))
        params = {'week': '2026-10-21'}
        response = self.client.get(self.url, params).json()
        self.assertEqual([e['id'] for e in response['events']], [wanted.pk, last.pk])
        self.assertEqual(response['events'][0]['fields']['start_date'], '2026-10-19')
        self.assertEqual(response['events'][0]['fields']['editorial_time'], '12am')
        self.assertEqual(self.client.get(self.url, {**params, 'status': 'approved', 'q': 'Autumn'}).json()['count'], 1)
        self.assertEqual(self.client.get(self.url, {**params, 'status': 'not_approved'}).json()['count'], 1)
        self.assertEqual(self.client.get(self.url, {'week': 'bad'}).status_code, 400)
        self.assertEqual(self.client.get(self.url, {'status': 'bad'}).status_code, 400)

    def test_recent_pagination_region_and_source_fallbacks(self):
        now = timezone.now()
        past_events = [self.event(starts_at=now - timedelta(days=i + 1)) for i in range(21)]
        future = self.event(starts_at=now + timedelta(days=1), description='Source description',
                            time_is_known=False, venue_name='Library', price_text='$5')
        expected_ids = [event.pk for event in reversed(past_events + [future])]
        Event.objects.filter(pk__in=expected_ids).update(created_at=now)
        other = Region.objects.create(name='Other', slug='other')
        self.event(region=other)
        data = self.client.get(self.url).json()
        self.assertEqual(data['count'], 22)
        self.assertEqual([event['id'] for event in data['events']], expected_ids[:20])
        fields = data['events'][0]['fields']
        self.assertEqual(fields['editorial_description'], 'Source description')
        self.assertEqual(fields['editorial_title'], 'Original event')
        self.assertEqual(fields['editorial_time'], '')
        self.assertEqual(fields['editorial_location'], 'Library')
        self.assertEqual(fields['editorial_price'], '$5')
        second_page = self.client.get(self.url, {'page': 2}).json()['events']
        self.assertEqual([event['id'] for event in second_page], expected_ids[20:])
        self.assertEqual(self.client.get(self.url, {'q': 'absent'}).json()['count'], 0)

    def test_title_search_orders_by_creation_time(self):
        now = timezone.now()
        future = self.event(starts_at=now + timedelta(days=1), canonical_title='Future market')
        self.event(starts_at=now - timedelta(days=2), canonical_title='Other event')
        earliest = self.event(starts_at=now - timedelta(days=100), editorial_title='Market day')
        latest = self.event(starts_at=now - timedelta(days=1), canonical_title='Market night')
        Event.objects.filter(pk=earliest.pk).update(created_at=now - timedelta(days=7))

        data = self.client.get(self.url, {'q': 'market'}).json()
        self.assertEqual([event['id'] for event in data['events']], [latest.pk, future.pk, earliest.pk])

    def test_approval_filter_includes_upcoming_events(self):
        future = self.event(starts_at=timezone.now() + timedelta(days=1), status=Event.Status.APPROVED)
        data = self.client.get(self.url, {'status': 'approved'}).json()
        self.assertEqual([event['id'] for event in data['events']], [future.pk])
