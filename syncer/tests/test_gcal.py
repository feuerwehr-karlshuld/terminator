from datetime import datetime, timezone as dt_timezone

from django.test import TestCase, override_settings

from syncer.gcal import refresh_from_ics_bytes
from syncer.hashing import build_payload
from syncer.models import (
    Appointment,
    EventProfile,
    MatchMode,
    SyncStatus,
    TargetChoice,
    TargetSyncState,
)

SAMPLE_ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//Test//EN
BEGIN:VEVENT
UID:series-1@example.test
DTSTART;TZID=Europe/Berlin:20261220T190000
DTEND;TZID=Europe/Berlin:20261220T210000
RRULE:FREQ=WEEKLY;COUNT=3
SUMMARY:Monats\xc3\xbcbung
LOCATION:Feuerwehrhaus
DESCRIPTION:From Google
END:VEVENT
BEGIN:VEVENT
UID:allday-1@example.test
DTSTART;VALUE=DATE:20261225
DTEND;VALUE=DATE:20261226
SUMMARY:Tag der offenen T\xc3\xbcr
STATUS:CONFIRMED
END:VEVENT
BEGIN:VEVENT
UID:single-1@example.test
DTSTART;TZID=Europe/Berlin:20261222T180000
DTEND;TZID=Europe/Berlin:20261222T200000
SUMMARY:Jugend\xc3\xbcbung Spezial
END:VEVENT
END:VCALENDAR
"""


@override_settings(SYNC_PAST_DAYS=0, SYNC_FUTURE_DAYS=30, TIME_ZONE="Europe/Berlin")
class GCalImportTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 18, 12, 0, tzinfo=dt_timezone.utc)

    def test_imports_recurring_allday_and_auto_matches_profiles(self):
        uebung = EventProfile.objects.create(
            name="Übung",
            text="Shared übung text",
            match_mode=MatchMode.CONTAINS,
            match_pattern="Monatsübung",
        )
        jugend = EventProfile.objects.create(
            name="Jugend",
            text="Shared jugend text",
            match_mode=MatchMode.PREFIX,
            match_pattern="Jugendübung",
        )

        res = refresh_from_ics_bytes(SAMPLE_ICS, now=self.now)
        self.assertEqual(res.created, 5)  # 3 recurring + 1 all-day + 1 single

        series_appts = Appointment.objects.filter(recurring_event_id="series-1@example.test")
        self.assertEqual(series_appts.count(), 3)
        self.assertTrue(all(a.profile_id == uebung.id for a in series_appts))

        allday = Appointment.objects.get(google_event_id="allday-1@example.test")
        self.assertTrue(allday.all_day)
        self.assertIsNone(allday.end_at)

        single = Appointment.objects.get(google_event_id="single-1@example.test")
        self.assertEqual(single.profile_id, jugend.id)

    def test_drift_detection_and_pending_delete(self):
        refresh_from_ics_bytes(SAMPLE_ICS, now=self.now)
        single = Appointment.objects.get(google_event_id="single-1@example.test")
        state = TargetSyncState.objects.create(
            appointment=single,
            target=TargetChoice.JSON_API,
            remote_id="remote-123",
            status=SyncStatus.SYNCED,
            last_synced_hash=build_payload(single, TargetChoice.JSON_API).payload_hash(),
        )

        # Modify title in feed -> should flip to out_of_sync
        updated_ics = SAMPLE_ICS.replace(
            b"SUMMARY:Jugend\xc3\xbcbung Spezial",
            b"SUMMARY:Jugend\xc3\xbcbung Geaendert",
        )
        res = refresh_from_ics_bytes(updated_ics, now=self.now)
        self.assertEqual(res.updated, 1)
        self.assertEqual(res.marked_out_of_sync, 1)
        state.refresh_from_db()
        self.assertEqual(state.status, SyncStatus.OUT_OF_SYNC)

        # Remove event from feed -> should flip to pending_delete
        without_single = SAMPLE_ICS.split(b"BEGIN:VEVENT\nUID:single-1")[0] + b"END:VCALENDAR\n"
        res2 = refresh_from_ics_bytes(without_single, now=self.now)
        self.assertEqual(res2.marked_pending_delete, 1)
        state.refresh_from_db()
        self.assertEqual(state.status, SyncStatus.PENDING_DELETE)
        single.refresh_from_db()
        self.assertTrue(single.missing_from_source)

    def test_empty_feed_safety_guard(self):
        refresh_from_ics_bytes(SAMPLE_ICS, now=self.now)
        single = Appointment.objects.get(google_event_id="single-1@example.test")
        TargetSyncState.objects.create(
            appointment=single,
            target=TargetChoice.DJANGO_CMS,
            remote_id="42",
            status=SyncStatus.SYNCED,
            last_synced_hash="abc",
        )

        empty_ics = b"BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR\n"
        res = refresh_from_ics_bytes(empty_ics, now=self.now)
        self.assertTrue(res.warning)
        self.assertEqual(res.marked_pending_delete, 0)
        st = TargetSyncState.objects.get(appointment=single, target=TargetChoice.DJANGO_CMS)
        self.assertEqual(st.status, SyncStatus.SYNCED)
