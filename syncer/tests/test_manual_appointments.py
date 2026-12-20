from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from syncer.adapters.base import SyncResult
from syncer.backup import export_database_json, import_database_json
from syncer.crypto import encrypt_auth_state
from syncer.gcal import refresh_from_ics_bytes
from syncer.models import (
    Appointment,
    AuthStatus,
    EventProfile,
    MatchMode,
    SyncStatus,
    TargetChoice,
    TargetSession,
    TargetSyncState,
)
from syncer.services import sync_appointment_to_target

User = get_user_model()


class ManualAppointmentTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="tester", password="pw")
        self.client.force_login(self.user)
        self.now = timezone.now()

    def test_create_manual_appointment_auto_matches_profile_and_renders_detail(self):
        prof = EventProfile.objects.create(
            name="Monatsübung",
            subtitle="Alle Aktiven",
            match_mode=MatchMode.PREFIX,
            match_pattern="Monatsübung",
        )
        target_date = (timezone.localtime(self.now).date() + timedelta(days=3)).isoformat()
        resp = self.client.post(
            reverse("appointment_create"),
            {
                "title": "Monatsübung Extra",
                "start_date": target_date,
                "start_time": "19:00",
                "end_time": "21:00",
                "location": "Gerätehaus",
                "google_description": "Bitte pünktlich",
                "sync_enabled": "on",
            },
        )
        self.assertEqual(resp.status_code, 302)
        appt = Appointment.objects.get(title="Monatsübung Extra")
        self.assertEqual(appt.source, Appointment.SOURCE_MANUAL)
        self.assertTrue(appt.is_manual)
        self.assertTrue(appt.google_event_id.startswith("manual-"))
        self.assertEqual(appt.profile, prof)
        self.assertFalse(appt.all_day)
        self.assertEqual(appt.resolved_subtitle, "Alle Aktiven")

        detail_resp = self.client.get(reverse("appointment_detail", args=[appt.pk]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "Manual Appointment")
        self.assertContains(detail_resp, "Edit base details")

    def test_create_manual_all_day_and_validation_errors(self):
        target_date = (timezone.localtime(self.now).date() + timedelta(days=4)).isoformat()

        # Missing start_time when not all_day
        bad_resp = self.client.post(
            reverse("appointment_create"),
            {
                "title": "Missing Time",
                "start_date": target_date,
            },
        )
        self.assertEqual(bad_resp.status_code, 200)
        self.assertFalse(Appointment.objects.filter(title="Missing Time").exists())

        # End time before start time
        bad_end = self.client.post(
            reverse("appointment_create"),
            {
                "title": "Bad End Time",
                "start_date": target_date,
                "start_time": "19:00",
                "end_time": "18:00",
            },
        )
        self.assertEqual(bad_end.status_code, 200)
        self.assertFalse(Appointment.objects.filter(title="Bad End Time").exists())

        # Valid all-day appointment
        ok_resp = self.client.post(
            reverse("appointment_create"),
            {
                "title": "Tag der offenen Tür",
                "start_date": target_date,
                "all_day": "on",
                "sync_enabled": "on",
            },
        )
        self.assertEqual(ok_resp.status_code, 302)
        appt = Appointment.objects.get(title="Tag der offenen Tür")
        self.assertTrue(appt.all_day)
        self.assertIsNone(appt.end_at)

    def test_edit_manual_appointment_marks_drift_and_gcal_edit_blocked(self):
        manual = Appointment.objects.create(
            source=Appointment.SOURCE_MANUAL,
            google_event_id=Appointment.generate_manual_event_id(),
            title="Local Event",
            start_at=self.now + timedelta(days=2),
        )
        state = TargetSyncState.objects.create(
            appointment=manual,
            target=TargetChoice.DJANGO_CMS,
            remote_id="99",
            status=SyncStatus.SYNCED,
            last_synced_hash="outdated-hash",
        )
        new_date = (timezone.localtime(self.now).date() + timedelta(days=5)).isoformat()
        resp = self.client.post(
            reverse("appointment_edit", args=[manual.pk]),
            {
                "title": "Local Event Updated",
                "start_date": new_date,
                "start_time": "20:00",
                "sync_enabled": "on",
            },
        )
        self.assertEqual(resp.status_code, 302)
        manual.refresh_from_db()
        state.refresh_from_db()
        self.assertEqual(manual.title, "Local Event Updated")
        self.assertEqual(state.status, SyncStatus.OUT_OF_SYNC)

        # GCal appointment cannot be edited via appointment_edit
        gcal_appt = Appointment.objects.create(
            source=Appointment.SOURCE_GCAL,
            google_event_id="gcal-1",
            title="GCal Event",
            start_at=self.now + timedelta(days=2),
        )
        gcal_resp = self.client.get(reverse("appointment_edit", args=[gcal_appt.pk]))
        self.assertEqual(gcal_resp.status_code, 302)

    def test_delete_manual_appointment_respects_remote_id_guard(self):
        manual = Appointment.objects.create(
            source=Appointment.SOURCE_MANUAL,
            google_event_id=Appointment.generate_manual_event_id(),
            title="Deletable",
            start_at=self.now + timedelta(days=2),
        )
        state = TargetSyncState.objects.create(
            appointment=manual,
            target=TargetChoice.JSON_API,
            remote_id="remote-123",
            status=SyncStatus.SYNCED,
        )
        # Refused while remote_id is present
        resp_blocked = self.client.post(reverse("appointment_delete", args=[manual.pk]))
        self.assertEqual(resp_blocked.status_code, 302)
        self.assertTrue(Appointment.objects.filter(pk=manual.pk).exists())

        # Allowed once remote_id is cleared
        state.remote_id = ""
        state.save()
        resp_ok = self.client.post(reverse("appointment_delete", args=[manual.pk]))
        self.assertEqual(resp_ok.status_code, 302)
        self.assertFalse(Appointment.objects.filter(pk=manual.pk).exists())

        # GCal appointment cannot be deleted via appointment_delete
        gcal_appt = Appointment.objects.create(
            source=Appointment.SOURCE_GCAL,
            google_event_id="gcal-nodelete",
            title="GCal Event",
            start_at=self.now + timedelta(days=2),
        )
        resp_gcal = self.client.post(reverse("appointment_delete", args=[gcal_appt.pk]))
        self.assertEqual(resp_gcal.status_code, 302)
        self.assertTrue(Appointment.objects.filter(pk=gcal_appt.pk).exists())

    def test_gcal_refresh_does_not_mark_manual_appointments_missing(self):
        manual = Appointment.objects.create(
            source=Appointment.SOURCE_MANUAL,
            google_event_id=Appointment.generate_manual_event_id(),
            title="Manual Stays Intact",
            start_at=self.now + timedelta(days=2),
        )
        TargetSyncState.objects.create(
            appointment=manual,
            target=TargetChoice.DJANGO_CMS,
            remote_id="501",
            status=SyncStatus.SYNCED,
        )
        dt_str = (timezone.localtime(self.now).date() + timedelta(days=1)).strftime("%Y%m%d")
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:gcal-other@example.test\r\n"
            f"DTSTART;VALUE=DATE:{dt_str}\r\n"
            "SUMMARY:GCal Event\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        ).encode("utf-8")

        res = refresh_from_ics_bytes(ics, now=self.now)
        self.assertEqual(res.created, 1)
        self.assertEqual(res.marked_pending_delete, 0)
        manual.refresh_from_db()
        self.assertFalse(manual.missing_from_source)
        self.assertEqual(
            manual.sync_states.get(target=TargetChoice.DJANGO_CMS).status,
            SyncStatus.SYNCED,
        )

    @override_settings(COOKIE_ENCRYPTION_KEY="MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=")
    def test_sync_and_backup_preserve_manual_source(self):
        manual = Appointment.objects.create(
            source=Appointment.SOURCE_MANUAL,
            google_event_id=Appointment.generate_manual_event_id(),
            title="Syncable Manual",
            start_at=self.now + timedelta(days=2),
        )
        TargetSession.objects.create(
            target=TargetChoice.DJANGO_CMS,
            auth_status=AuthStatus.CONNECTED,
            encrypted_auth_state=encrypt_auth_state({"sessionid": "test"}),
        )
        with patch("syncer.services.get_adapter") as mock_get_adapter:
            adapter = mock_get_adapter.return_value
            adapter.refresh_auth.return_value = None
            adapter.create.return_value = SyncResult(
                ok=True, remote_id="777"
            )
            ok, msg, auth_expired = sync_appointment_to_target(manual, TargetChoice.DJANGO_CMS)
        self.assertTrue(ok, msg)
        self.assertFalse(auth_expired)

        exported = export_database_json()
        self.assertEqual(exported["appointments"][0]["source"], Appointment.SOURCE_MANUAL)

        # Older backup without 'source' key defaults to SOURCE_GCAL
        legacy_payload = {
            "version": 1,
            "profiles": [],
            "appointments": [
                {
                    "google_event_id": "legacy-1",
                    "title": "Legacy",
                    "start_at": (self.now + timedelta(days=1)).isoformat(),
                }
            ],
            "sync_states": [],
        }
        import_database_json(legacy_payload, mode="replace_all")
        self.assertEqual(
            Appointment.objects.get(google_event_id="legacy-1").source,
            Appointment.SOURCE_GCAL,
        )

        # Re-importing exported payload restores SOURCE_MANUAL
        import_database_json(exported, mode="replace_all")
        self.assertEqual(
            Appointment.objects.get(google_event_id=manual.google_event_id).source,
            Appointment.SOURCE_MANUAL,
        )
