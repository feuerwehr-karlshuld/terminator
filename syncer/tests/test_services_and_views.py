from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from syncer.adapters.base import AuthCheckResult, LoginResult, RemoteCheckResult, SyncResult
from syncer.models import (
    Appointment,
    AuthStatus,
    EventProfile,
    SyncStatus,
    TargetChoice,
    TargetSession,
    TargetSyncState,
)
from syncer.services import (
    propagate_profile_drift,
    sign_in_target,
    sync_appointment_to_target,
    sync_appointments_batch,
)

TEST_FERNET_KEY = Fernet.generate_key().decode()


class _FakeAdapter:
    def __init__(self, *, auth_status=AuthStatus.CONNECTED, fail_auth_on_sync=False):
        self.auth_status = auth_status
        self.fail_auth_on_sync = fail_auth_on_sync
        self.calls = []

    def login(self, username, password):
        return LoginResult(
            ok=True,
            auth_state={"cookies": [{"name": "sid", "value": "tok", "domain": "t", "path": "/"}]},
            account_label=username,
        )

    def check_auth(self, auth_state):
        return AuthCheckResult(status=self.auth_status, error="" if self.auth_status == AuthStatus.CONNECTED else "Expired")

    def create(self, auth_state, payload):
        self.calls.append(("create", payload.title))
        if self.fail_auth_on_sync:
            return SyncResult(ok=False, auth_expired=True, error="Session expired")
        return SyncResult(ok=True, remote_id="rem-101")

    def update(self, auth_state, remote_id, payload):
        self.calls.append(("update", remote_id, payload.title))
        if self.fail_auth_on_sync:
            return SyncResult(ok=False, auth_expired=True, error="Session expired")
        return SyncResult(ok=True, remote_id=remote_id)

    def delete(self, auth_state, remote_id):
        self.calls.append(("delete", remote_id))
        return SyncResult(ok=True, remote_id="")

    def verify_remote(self, auth_state, remote_id):
        self.calls.append(("verify", remote_id))
        return RemoteCheckResult(exists=True)


@override_settings(COOKIE_ENCRYPTION_KEY=TEST_FERNET_KEY, SYNC_REQUEST_DELAY_SECONDS=0)
class ServiceAndViewTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="admin", password="pw")
        self.profile = EventProfile.objects.create(name="Übung", text="Desc v1")
        self.appt = Appointment.objects.create(
            google_event_id="svc-evt-1",
            profile=self.profile,
            title="Monatsübung",
            start_at=timezone.now() + timedelta(days=5),
            end_at=timezone.now() + timedelta(days=5, hours=2),
        )

    def test_pass_through_login_never_stores_password(self):
        fake = _FakeAdapter()
        with patch("syncer.services.get_adapter", return_value=fake):
            ok, _ = sign_in_target(TargetChoice.DJANGO_CMS, "editor", "super-secret-password")
        self.assertTrue(ok)
        session = TargetSession.objects.get(target=TargetChoice.DJANGO_CMS)
        self.assertEqual(session.auth_status, AuthStatus.CONNECTED)
        self.assertNotIn(b"super-secret-password", bytes(session.encrypted_auth_state))
        self.assertNotIn("super-secret-password", session.account_label)

    def test_explicit_sync_and_profile_drift_propagation(self):
        fake = _FakeAdapter()
        with patch("syncer.services.get_adapter", return_value=fake):
            sign_in_target(TargetChoice.DJANGO_CMS, "editor", "pw")
            ok, _, expired = sync_appointment_to_target(self.appt, TargetChoice.DJANGO_CMS)
        self.assertTrue(ok)
        self.assertFalse(expired)
        self.assertEqual(fake.calls, [("create", "Monatsübung")])

        state = TargetSyncState.objects.get(appointment=self.appt, target=TargetChoice.DJANGO_CMS)
        self.assertEqual(state.remote_id, "rem-101")
        self.assertEqual(state.status, SyncStatus.SYNCED)

        # Updating profile marks synced appointment out_of_sync without pushing live
        self.profile.text = "Desc v2"
        self.profile.save()
        changed = propagate_profile_drift(self.profile)
        self.assertEqual(changed, 1)
        state.refresh_from_db()
        self.assertEqual(state.status, SyncStatus.OUT_OF_SYNC)
        self.assertEqual(len(fake.calls), 1)  # Still only the original create call!

    def test_batch_sync_aborts_target_on_auth_expiry(self):
        fake = _FakeAdapter(fail_auth_on_sync=True)
        appt2 = Appointment.objects.create(
            google_event_id="svc-evt-2",
            title="Second Event",
            start_at=timezone.now() + timedelta(days=6),
        )
        with patch("syncer.services.get_adapter", return_value=fake):
            sign_in_target(TargetChoice.DJANGO_CMS, "editor", "pw")
            summary = sync_appointments_batch([self.appt, appt2], targets=[TargetChoice.DJANGO_CMS])
        # Should stop after FIRST auth expiry, not hammer target with appt2
        self.assertEqual(len(fake.calls), 1)
        self.assertIn(TargetChoice.DJANGO_CMS, summary.aborted_targets)
        self.assertEqual(
            TargetSession.objects.get(target=TargetChoice.DJANGO_CMS).auth_status,
            AuthStatus.EXPIRED,
        )

    def test_views_require_login_and_render_cleanly(self):
        resp = self.client.get(reverse("appointments_list"))
        self.assertRedirects(resp, f"{reverse('login')}?next={reverse('appointments_list')}")

        self.client.force_login(self.user)
        for url in [
            reverse("appointments_list"),
            reverse("appointment_detail", args=[self.appt.pk]),
            reverse("profiles_list"),
            reverse("profile_create"),
            reverse("profile_edit", args=[self.profile.pk]),
            reverse("connections"),
        ]:
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, f"Failed rendering {url}")

    def test_initadmin_creates_and_updates_superuser_and_logs_in(self):
        import io
        import os
        from django.core.management import call_command

        out = io.StringIO()
        with patch.dict(os.environ, {"ADMIN_USERNAME": "auto_admin", "ADMIN_PASSWORD": "initial-pw"}):
            call_command("initadmin", stdout=out)
        self.assertIn("Created superuser 'auto_admin'", out.getvalue())
        self.assertTrue(self.client.login(username="auto_admin", password="initial-pw"))

        out2 = io.StringIO()
        with patch.dict(os.environ, {"ADMIN_USERNAME": "auto_admin", "ADMIN_PASSWORD": "rotated-pw"}):
            call_command("initadmin", stdout=out2)
        self.assertIn("Updated password", out2.getvalue())
        self.assertFalse(self.client.login(username="auto_admin", password="initial-pw"))
        self.assertTrue(self.client.login(username="auto_admin", password="rotated-pw"))

    def test_time_only_override_keeps_google_date_fixed(self):
        from datetime import time
        from zoneinfo import ZoneInfo

        berlin = ZoneInfo("Europe/Berlin")
        # 2026-06-01 19:00-21:00 Europe/Berlin
        appt = Appointment.objects.create(
            google_event_id="time-override-1",
            title="Übung",
            start_at=datetime(2026, 6, 1, 17, 0, tzinfo=dt_timezone.utc),
            end_at=datetime(2026, 6, 1, 19, 0, tzinfo=dt_timezone.utc),
            override_start_time=time(18, 30),
            override_end_time=time(20, 45),
        )
        local_start = appt.resolved_start_at.astimezone(berlin)
        local_end = appt.resolved_end_at.astimezone(berlin)
        self.assertEqual(local_start.date().isoformat(), "2026-06-01")
        self.assertEqual((local_start.hour, local_start.minute), (18, 30))
        self.assertEqual(local_end.date().isoformat(), "2026-06-01")
        self.assertEqual((local_end.hour, local_end.minute), (20, 45))

    def test_all_day_event_with_time_override_clears_all_day_for_targets(self):
        from datetime import time
        from syncer.hashing import build_payload

        appt = Appointment.objects.create(
            google_event_id="allday-override-1",
            title="Geräteprüfung",
            start_at=datetime(2027, 1, 3, 23, 0, tzinfo=dt_timezone.utc),  # 2027-01-04 00:00 Berlin
            all_day=True,
            override_start_time=time(18, 0),
            override_end_time=time(20, 0),
        )
        self.assertFalse(appt.resolved_all_day)
        cms_preview = build_payload(appt, TargetChoice.DJANGO_CMS).django_cms_preview()
        self.assertFalse(cms_preview["ganztaegig"])
        self.assertEqual(cms_preview["start_0"], "04.01.2027")
        self.assertEqual(cms_preview["start_1"], "18:00:00")
        self.assertEqual(cms_preview["end_0"], "04.01.2027")
        self.assertEqual(cms_preview["end_1"], "20:00:00")

    def test_appointment_detail_prefills_fields_from_loaded_profile(self):
        from syncer.forms import AppointmentEditForm

        self.profile.override_title = "Profile Title"
        self.profile.subtitle = "Profile Sub"
        self.profile.location = "Profile Loc"
        self.profile.text = "<p>Profile Text</p>"
        self.profile.save()

        form = AppointmentEditForm(instance=self.appt)
        self.assertEqual(form.initial["override_title"], "Profile Title")
        self.assertEqual(form.initial["override_subtitle"], "Profile Sub")
        self.assertEqual(form.initial["override_location"], "Profile Loc")
        self.assertEqual(form.initial["override_text"], "<p>Profile Text</p>")

    def test_location_resolution_and_payload_mapping(self):
        from syncer.hashing import build_payload

        self.profile.location = "Gerätehaus Karlshuld"
        self.profile.save()
        self.appt.location = "Google Location"
        self.appt.save()

        # Profile location overrides Google location when override_location is blank
        self.assertEqual(self.appt.resolved_location, "Gerätehaus Karlshuld")
        cms_preview = build_payload(self.appt, TargetChoice.DJANGO_CMS).django_cms_preview()
        api_preview = build_payload(self.appt, TargetChoice.JSON_API).json_api_preview()
        self.assertEqual(cms_preview["bezeichnung_adresse"], "Gerätehaus Karlshuld")
        self.assertEqual(api_preview["location"], "Gerätehaus Karlshuld")

        # Appointment override_location overrides both
        self.appt.override_location = "Schulungsraum"
        self.appt.save()
        self.assertEqual(self.appt.resolved_location, "Schulungsraum")
        self.assertEqual(
            build_payload(self.appt, TargetChoice.DJANGO_CMS).django_cms_preview()["bezeichnung_adresse"],
            "Schulungsraum",
        )
        self.assertEqual(
            build_payload(self.appt, TargetChoice.JSON_API).json_api_preview()["location"],
            "Schulungsraum",
        )

    def test_override_title_resolution_and_profile_actions(self):
        from syncer.hashing import build_payload

        self.client.force_login(self.user)
        self.profile.override_title = "Profile Override Title"
        self.profile.save()
        self.appt.title = "Google Title"
        self.appt.save()

        # Profile override_title overrides Google title when appointment override_title is blank
        self.assertEqual(self.appt.resolved_title, "Profile Override Title")
        self.assertEqual(
            build_payload(self.appt, TargetChoice.DJANGO_CMS).django_cms_preview()["titel"],
            "Profile Override Title",
        )
        self.assertEqual(
            build_payload(self.appt, TargetChoice.JSON_API).json_api_preview()["title"],
            "Profile Override Title",
        )

        # Appointment override_title overrides both
        self.appt.override_title = "Single Override Title"
        self.appt.save()
        self.assertEqual(self.appt.resolved_title, "Single Override Title")

        # GET appointment_detail exposes override_title in profiles_data
        url = reverse("appointment_detail", args=[self.appt.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.context["profiles_data"][str(self.profile.pk)]["override_title"],
            "Profile Override Title",
        )

        # save_settings clears redundant override_title matching profile.override_title
        self.client.post(
            url,
            {
                "action": "save_settings",
                "profile": str(self.profile.pk),
                "override_title": "Profile Override Title",
                "override_start_time": "",
                "override_end_time": "",
                "override_location": "",
                "override_subtitle": "",
                "override_text": "",
                "sync_enabled": "on",
            },
        )
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.override_title, "")
        self.assertEqual(self.appt.resolved_title, "Profile Override Title")

        # save_as_new_profile copies override_title to new profile and clears it on appointment
        self.client.post(
            url,
            {
                "action": "save_as_new_profile",
                "new_profile_name": "Titled Profile",
                "profile": "",
                "override_title": "Custom New Title",
                "override_start_time": "",
                "override_end_time": "",
                "override_location": "",
                "override_subtitle": "",
                "override_text": "",
                "sync_enabled": "on",
            },
        )
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.profile.name, "Titled Profile")
        self.assertEqual(self.appt.profile.override_title, "Custom New Title")
        self.assertEqual(self.appt.override_title, "")
        self.assertEqual(self.appt.resolved_title, "Custom New Title")

        # update_profile updates override_title on profile and clears it on appointment
        self.client.post(
            url,
            {
                "action": "update_profile",
                "profile": str(self.appt.profile.pk),
                "override_title": "Updated Profile Title",
                "override_start_time": "",
                "override_end_time": "",
                "override_location": "",
                "override_subtitle": "",
                "override_text": "",
                "sync_enabled": "on",
            },
        )
        self.appt.refresh_from_db()
        self.appt.profile.refresh_from_db()
        self.assertEqual(self.appt.profile.override_title, "Updated Profile Title")
        self.assertEqual(self.appt.override_title, "")

    def test_save_as_new_profile_and_update_loaded_profile_from_appointment_detail(self):
        self.client.force_login(self.user)
        appt_no_profile = Appointment.objects.create(
            google_event_id="prof-save-1",
            title="Geräteprüfung",
            start_at=timezone.now() + timedelta(days=3),
            end_at=timezone.now() + timedelta(days=3, hours=2),
            location="Gerätehaus",
            google_description="Original text",
        )
        url = reverse("appointment_detail", args=[appt_no_profile.pk])

        # 1. Save as new profile
        resp = self.client.post(
            url,
            {
                "action": "save_as_new_profile",
                "new_profile_name": "Prüfung Profil",
                "profile": "",
                "override_title": "",
                "override_start_time": "",
                "override_end_time": "",
                "override_location": "Feuerwehrhaus",
                "override_subtitle": "Jährliche Prüfung",
                "override_text": "<p>Bitte pünktlich</p>",
                "sync_enabled": "on",
            },
        )
        self.assertRedirects(resp, url)
        appt_no_profile.refresh_from_db()
        self.assertIsNotNone(appt_no_profile.profile)
        created_profile = appt_no_profile.profile
        self.assertEqual(created_profile.name, "Prüfung Profil")
        self.assertEqual(created_profile.location, "Feuerwehrhaus")
        self.assertEqual(created_profile.subtitle, "Jährliche Prüfung")
        self.assertEqual(created_profile.text, "<p>Bitte pünktlich</p>")
        self.assertEqual(created_profile.default_duration_minutes, 120)
        # Overrides promoted to profile should be cleared on the appointment
        self.assertEqual(appt_no_profile.override_location, "")
        self.assertEqual(appt_no_profile.override_subtitle, "")
        self.assertEqual(appt_no_profile.override_text, "")

        # 2. Link a second synced appointment to the same profile, then update profile from appt_no_profile
        other_appt = Appointment.objects.create(
            google_event_id="prof-save-2",
            profile=created_profile,
            title="Geräteprüfung 2",
            start_at=timezone.now() + timedelta(days=10),
            end_at=timezone.now() + timedelta(days=10, hours=2),
        )
        other_state = TargetSyncState.objects.create(
            appointment=other_appt,
            target=TargetChoice.JSON_API,
            remote_id="rem-other",
            status=SyncStatus.SYNCED,
            last_synced_hash="stale-hash",
        )

        resp2 = self.client.post(
            url,
            {
                "action": "update_profile",
                "profile": str(created_profile.pk),
                "override_title": "",
                "override_start_time": "",
                "override_end_time": "",
                "override_location": "Neuer Standort",
                "override_subtitle": "",
                "override_text": "",
                "sync_enabled": "on",
            },
        )
        self.assertRedirects(resp2, url)
        created_profile.refresh_from_db()
        self.assertEqual(created_profile.location, "Neuer Standort")
        self.assertEqual(created_profile.subtitle, "Jährliche Prüfung")
        other_state.refresh_from_db()
        self.assertEqual(other_state.status, SyncStatus.OUT_OF_SYNC)

    def test_dont_sync_bulk_toggle_and_ignored_by_syncs(self):
        from syncer.services import sync_appointment_to_target, sync_appointments_batch

        self.client.force_login(self.user)
        # Previously synced appointment
        state = TargetSyncState.objects.create(
            appointment=self.appt,
            target=TargetChoice.JSON_API,
            remote_id="rem-synced-1",
            status=SyncStatus.OUT_OF_SYNC,
            last_synced_hash="old-hash",
        )

        # Mark as Don't sync via bulk action
        resp = self.client.post(
            reverse("bulk_action"),
            {"action": "disable_sync", "appointment_ids": [str(self.appt.pk)]},
        )
        self.assertRedirects(resp, reverse("appointments_list"))
        self.appt.refresh_from_db()
        self.assertFalse(self.appt.sync_enabled)

        # Appears in dont_sync filter, excluded from out_of_sync filter
        r_dont = self.client.get(reverse("appointments_list") + "?filter=dont_sync")
        self.assertContains(r_dont, self.appt.title)
        r_needs = self.client.get(reverse("appointments_list") + "?filter=out_of_sync")
        self.assertNotContains(r_needs, self.appt.title)

        # Ignored by direct sync and batch sync even though it was synced before
        ok, msg, _ = sync_appointment_to_target(
            self.appt, TargetChoice.JSON_API, auth_state={"accessToken": "tok", "organizationId": "org"}
        )
        self.assertFalse(ok)
        self.assertIn("disabled", msg.lower())

        with patch("syncer.services.check_target_session") as mock_check:
            mock_check.return_value = MagicMock(auth_status=AuthStatus.CONNECTED)
            with patch("syncer.services._load_auth_state_checked", return_value=({"accessToken": "t"}, "")):
                with patch("syncer.services.get_adapter") as mock_get_adapter:
                    summary = sync_appointments_batch([self.appt], only_needed=False)
                    self.assertEqual(summary.synced, 0)
                    self.assertEqual(summary.skipped, 1)
                    mock_get_adapter.assert_not_called()

        # Re-enable sync via bulk action
        resp2 = self.client.post(
            reverse("bulk_action"),
            {"action": "enable_sync", "appointment_ids": [str(self.appt.pk)]},
        )
        self.assertRedirects(resp2, reverse("appointments_list"))
        self.appt.refresh_from_db()
        self.assertTrue(self.appt.sync_enabled)
        state.refresh_from_db()

    def test_batch_delete_selected_from_overview(self):
        self.client.force_login(self.user)
        appt2 = Appointment.objects.create(
            google_event_id="batch-del-2",
            title="Zweiter Termin",
            start_at=timezone.now() + timedelta(days=5),
        )
        s1_cms = TargetSyncState.objects.create(
            appointment=self.appt,
            target=TargetChoice.DJANGO_CMS,
            remote_id="101",
            status=SyncStatus.SYNCED,
        )
        s1_api = TargetSyncState.objects.create(
            appointment=self.appt,
            target=TargetChoice.JSON_API,
            remote_id="uuid-101",
            status=SyncStatus.SYNCED,
        )
        s2_api = TargetSyncState.objects.create(
            appointment=appt2,
            target=TargetChoice.JSON_API,
            remote_id="uuid-202",
            status=SyncStatus.SYNCED,
        )

        mock_adapter = MagicMock()
        mock_adapter.delete.return_value = SyncResult(ok=True, remote_id="")

        with patch("syncer.services.check_target_session") as mock_check:
            mock_check.return_value = MagicMock(auth_status=AuthStatus.CONNECTED)
            with patch(
                "syncer.services._load_auth_state_checked",
                return_value=({"cookies": [{"name": "s", "value": "v"}]}, ""),
            ):
                with patch("syncer.services.get_adapter", return_value=mock_adapter):
                    resp = self.client.post(
                        reverse("bulk_action"),
                        {
                            "action": "delete_selected",
                            "appointment_ids": [str(self.appt.pk), str(appt2.pk)],
                        },
                    )
        self.assertRedirects(resp, reverse("appointments_list"))
        self.assertEqual(mock_adapter.delete.call_count, 3)
        for st in (s1_cms, s1_api, s2_api):
            st.refresh_from_db()
            self.assertEqual(st.remote_id, "")
            self.assertEqual(st.status, SyncStatus.PENDING)

    def test_heimat_info_account_and_push_resolution_and_selective_batch_sync(self):
        jugend_profile = EventProfile.objects.create(
            name="Jugendübung",
            text="Jugend",
            heimat_info_target=TargetChoice.JSON_API_JUGEND,
            heimat_info_push=True,
        )
        jugend_appt = Appointment.objects.create(
            google_event_id="svc-jugend-1",
            profile=jugend_profile,
            title="Jugendübung",
            start_at=timezone.now() + timedelta(days=4),
        )

        # Defaults on Feuerwehr Karlshuld profile/appointment
        self.assertEqual(self.appt.resolved_heimat_info_target, TargetChoice.JSON_API)
        self.assertFalse(self.appt.resolved_heimat_info_push)
        self.assertEqual(
            self.appt.active_targets([TargetChoice.DJANGO_CMS, TargetChoice.JSON_API, TargetChoice.JSON_API_JUGEND]),
            [TargetChoice.DJANGO_CMS, TargetChoice.JSON_API],
        )

        # Jugend profile settings
        self.assertEqual(jugend_appt.resolved_heimat_info_target, TargetChoice.JSON_API_JUGEND)
        self.assertTrue(jugend_appt.resolved_heimat_info_push)
        self.assertEqual(
            jugend_appt.active_targets([TargetChoice.DJANGO_CMS, TargetChoice.JSON_API, TargetChoice.JSON_API_JUGEND]),
            [TargetChoice.DJANGO_CMS, TargetChoice.JSON_API_JUGEND],
        )

        # Batch sync should push self.appt -> (django_cms, json_api) and jugend_appt -> (django_cms, json_api_jugend)
        adapters = {
            TargetChoice.DJANGO_CMS: _FakeAdapter(),
            TargetChoice.JSON_API: _FakeAdapter(),
            TargetChoice.JSON_API_JUGEND: _FakeAdapter(),
        }
        with patch("syncer.services.get_adapter", side_effect=lambda t: adapters[t]):
            sign_in_target(TargetChoice.DJANGO_CMS, "cms-user", "pw")
            sign_in_target(TargetChoice.JSON_API, "ffw-user", "pw")
            sign_in_target(TargetChoice.JSON_API_JUGEND, "jf-user", "pw")
            summary = sync_appointments_batch([self.appt, jugend_appt], only_needed=True)

        self.assertEqual(summary.synced, 4)
        self.assertEqual(summary.failed, 0)
        self.assertEqual(len(adapters[TargetChoice.DJANGO_CMS].calls), 2)
        self.assertEqual(adapters[TargetChoice.JSON_API].calls, [("create", "Monatsübung")])
        self.assertEqual(adapters[TargetChoice.JSON_API_JUGEND].calls, [("create", "Jugendübung")])

        # Toggling push on profile marks only json_api_jugend out_of_sync, not django_cms
        jugend_profile.heimat_info_push = False
        jugend_profile.save()
        changed = propagate_profile_drift(jugend_profile)
        self.assertEqual(changed, 1)
        self.assertEqual(
            TargetSyncState.objects.get(appointment=jugend_appt, target=TargetChoice.DJANGO_CMS).status,
            SyncStatus.SYNCED,
        )
        self.assertEqual(
            TargetSyncState.objects.get(appointment=jugend_appt, target=TargetChoice.JSON_API_JUGEND).status,
            SyncStatus.OUT_OF_SYNC,
        )

        # Overview page shows both account and push badges
        self.appt.override_heimat_info_push = True
        self.appt.save()
        self.client.force_login(self.user)
        resp = self.client.get(reverse("appointments_list"))
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        self.assertIn("Jugendfeuerwehr", content)
        self.assertIn("Feuerwehr Karlshuld", content)
        self.assertIn("Push: On", content)
        self.assertIn("Push: Off", content)

    def test_detail_form_persists_heimat_info_target_and_push_overrides(self):
        self.client.force_login(self.user)
        resp = self.client.post(
            reverse("appointment_detail", args=[self.appt.pk]),
            {
                "action": "save_settings",
                "profile": str(self.profile.pk),
                "override_title": "",
                "override_start_time": "",
                "override_end_time": "",
                "override_location": "",
                "override_subtitle": "",
                "override_text": "",
                "override_image_url": "",
                "override_django_cms_filer_id": "",
                "override_image_text": "",
                "override_heimat_info_target": TargetChoice.JSON_API_JUGEND,
                "override_heimat_info_push": "true",
                "sync_enabled": "on",
            },
        )
        self.assertRedirects(resp, reverse("appointment_detail", args=[self.appt.pk]))
        self.appt.refresh_from_db()
        self.assertEqual(self.appt.resolved_heimat_info_target, TargetChoice.JSON_API_JUGEND)
        self.assertTrue(self.appt.resolved_heimat_info_push)

    def test_partial_batch_sync_failure_marks_failed_target_error_and_needs_sync(self):
        # Simulate heimat-info token expired while django_cms is connected
        already_synced = Appointment.objects.create(
            google_event_id="svc-already-synced",
            title="Bereits Synced",
            start_at=timezone.now() + timedelta(days=7),
        )
        TargetSyncState.objects.create(
            appointment=already_synced,
            target=TargetChoice.DJANGO_CMS,
            remote_id="cms-ok",
            status=SyncStatus.SYNCED,
        )
        TargetSyncState.objects.create(
            appointment=already_synced,
            target=TargetChoice.JSON_API,
            remote_id="api-ok",
            status=SyncStatus.SYNCED,
        )

        cms_adapter = _FakeAdapter(auth_status=AuthStatus.CONNECTED)
        api_adapter = _FakeAdapter(auth_status=AuthStatus.CONNECTED)
        adapters = {
            TargetChoice.DJANGO_CMS: cms_adapter,
            TargetChoice.JSON_API: api_adapter,
            TargetChoice.JSON_API_JUGEND: api_adapter,
        }
        with patch("syncer.services.get_adapter", side_effect=lambda t: adapters[t]):
            sign_in_target(TargetChoice.DJANGO_CMS, "cms-user", "pw")
            sign_in_target(TargetChoice.JSON_API, "api-user", "pw")
            # Now json_api token expires before batch sync
            api_adapter.auth_status = AuthStatus.EXPIRED
            summary = sync_appointments_batch([self.appt, already_synced], only_needed=True)

        self.assertEqual(summary.synced, 1)  # self.appt -> django_cms
        self.assertIn(TargetChoice.JSON_API, summary.aborted_targets)

        # self.appt must be SYNCED on django_cms and ERROR on json_api (NOT missing/in-sync!)
        cms_state = TargetSyncState.objects.get(appointment=self.appt, target=TargetChoice.DJANGO_CMS)
        api_state = TargetSyncState.objects.get(appointment=self.appt, target=TargetChoice.JSON_API)
        self.assertEqual(cms_state.status, SyncStatus.SYNCED)
        self.assertEqual(api_state.status, SyncStatus.ERROR)
        self.assertIn("expired", api_state.last_error.lower())

        # Already-synced appointment stays SYNCED on json_api
        self.assertEqual(
            TargetSyncState.objects.get(appointment=already_synced, target=TargetChoice.JSON_API).status,
            SyncStatus.SYNCED,
        )

        # UI "Needs sync" and "Errors" filters must both show self.appt
        self.client.force_login(self.user)
        resp_needs = self.client.get(reverse("appointments_list") + "?filter=out_of_sync")
        self.assertContains(resp_needs, self.appt.title)
        self.assertNotContains(resp_needs, already_synced.title)
        resp_err = self.client.get(reverse("appointments_list") + "?filter=errors")
        self.assertContains(resp_err, self.appt.title)

    def test_check_remote_clears_missing_appointment_and_marks_out_of_sync(self):
        TargetSyncState.objects.create(
            appointment=self.appt,
            target=TargetChoice.DJANGO_CMS,
            remote_id="123",
            status=SyncStatus.SYNCED,
            last_synced_hash="h1",
        )
        TargetSyncState.objects.create(
            appointment=self.appt,
            target=TargetChoice.JSON_API,
            remote_id="uuid-missing",
            status=SyncStatus.SYNCED,
            last_synced_hash="h2",
        )

        cms_adapter = _FakeAdapter()
        api_adapter = _FakeAdapter()
        api_adapter.verify_remote = lambda auth_state, remote_id: RemoteCheckResult(exists=False)
        adapters = {
            TargetChoice.DJANGO_CMS: cms_adapter,
            TargetChoice.JSON_API: api_adapter,
            TargetChoice.JSON_API_JUGEND: api_adapter,
        }

        self.client.force_login(self.user)
        with patch("syncer.services.get_adapter", side_effect=lambda t: adapters[t]):
            sign_in_target(TargetChoice.DJANGO_CMS, "cms-user", "pw")
            sign_in_target(TargetChoice.JSON_API, "api-user", "pw")
            resp = self.client.post(
                reverse("check_remote_all"),
                {"target": "heimat"},
            )
        self.assertRedirects(resp, reverse("appointments_list"))

        # CMS was not checked (per-target check was for heimat)
        self.assertEqual(cms_adapter.calls, [])
        cms_state = TargetSyncState.objects.get(appointment=self.appt, target=TargetChoice.DJANGO_CMS)
        self.assertEqual(cms_state.status, SyncStatus.SYNCED)
        self.assertEqual(cms_state.remote_id, "123")

        # heimat-info state was cleared and marked OUT_OF_SYNC so it can be re-created
        api_state = TargetSyncState.objects.get(appointment=self.appt, target=TargetChoice.JSON_API)
        self.assertEqual(api_state.status, SyncStatus.OUT_OF_SYNC)
        self.assertEqual(api_state.remote_id, "")
        self.assertEqual(api_state.last_synced_hash, "")
        self.assertIn("not found", api_state.last_error.lower())

        # Shows up in Needs sync filter
        resp_needs = self.client.get(reverse("appointments_list") + "?filter=out_of_sync")
        self.assertContains(resp_needs, self.appt.title)

    def test_unlink_remote_clears_target_state_without_calling_target_and_allows_resync(self):
        TargetSyncState.objects.create(
            appointment=self.appt,
            target=TargetChoice.DJANGO_CMS,
            remote_id="123",
            status=SyncStatus.SYNCED,
            last_synced_hash="h1",
            last_synced_at=timezone.now(),
        )
        TargetSyncState.objects.create(
            appointment=self.appt,
            target=TargetChoice.JSON_API,
            remote_id="uuid-deleted-on-target",
            status=SyncStatus.ERROR,
            last_synced_hash="h2",
            last_synced_at=timezone.now(),
            last_error="Unexpected HTTP 500.",
            last_response_excerpt="Server Error",
        )

        self.client.force_login(self.user)
        detail_resp = self.client.get(reverse("appointment_detail", args=[self.appt.pk]))
        self.assertContains(detail_resp, "Unlink in terminator")

        # Unlinking must not call get_adapter / make any remote request
        with patch("syncer.services.get_adapter", side_effect=AssertionError("Must not call adapter")):
            resp = self.client.post(
                reverse("unlink_remote", args=[self.appt.pk]),
                {"target": TargetChoice.JSON_API},
            )
        self.assertRedirects(resp, reverse("appointment_detail", args=[self.appt.pk]))

        # Other target is untouched
        cms_state = TargetSyncState.objects.get(appointment=self.appt, target=TargetChoice.DJANGO_CMS)
        self.assertEqual(cms_state.remote_id, "123")
        self.assertEqual(cms_state.status, SyncStatus.SYNCED)

        # Unlinked target is reset to PENDING with no remote_id or errors
        api_state = TargetSyncState.objects.get(appointment=self.appt, target=TargetChoice.JSON_API)
        self.assertEqual(api_state.remote_id, "")
        self.assertEqual(api_state.status, SyncStatus.PENDING)
        self.assertEqual(api_state.last_synced_hash, "")
        self.assertIsNone(api_state.last_synced_at)
        self.assertEqual(api_state.last_error, "")
        self.assertEqual(api_state.last_response_excerpt, "")

        # Now syncing that target calls create() (not update()) and gets a new remote_id
        api_adapter = _FakeAdapter()
        with patch("syncer.services.get_adapter", return_value=api_adapter):
            sign_in_target(TargetChoice.JSON_API, "api-user", "pw")
            sync_resp = self.client.post(
                reverse("sync_single", args=[self.appt.pk]),
                {"target": TargetChoice.JSON_API},
            )
        self.assertRedirects(sync_resp, reverse("appointment_detail", args=[self.appt.pk]))
        self.assertIn(("create", self.appt.title), api_adapter.calls)
        api_state.refresh_from_db()
        self.assertEqual(api_state.status, SyncStatus.SYNCED)
        self.assertTrue(api_state.remote_id)
        self.assertNotEqual(api_state.remote_id, "uuid-deleted-on-target")

    def test_unlink_remote_rejects_invalid_target(self):
        self.client.force_login(self.user)
        resp = self.client.post(
            reverse("unlink_remote", args=[self.appt.pk]),
            {"target": "nonexistent_target"},
        )
        self.assertRedirects(resp, reverse("appointment_detail", args=[self.appt.pk]))

    def test_connections_page_refreshes_heimat_info_tokens_on_open(self):
        from syncer.crypto import decrypt_auth_state, encrypt_auth_state

        cms_adapter = _FakeAdapter()
        cms_adapter.refresh_auth = MagicMock(side_effect=AssertionError("django_cms must not refresh"))

        new_exp = timezone.now() + timedelta(minutes=30)
        new_refresh_exp = timezone.now() + timedelta(days=30)

        api_adapter = _FakeAdapter()
        api_adapter.refresh_auth = MagicMock(
            return_value=LoginResult(
                ok=True,
                auth_state={
                    "accessToken": "new-access-ffw",
                    "refreshToken": "new-refresh-ffw",
                    "organizationId": "org-ffw",
                },
                token_expires_at=new_exp,
                refresh_expires_at=new_refresh_exp,
            )
        )

        jugend_adapter = _FakeAdapter()
        jugend_adapter.refresh_auth = MagicMock(
            return_value=LoginResult(
                ok=False,
                error="Refresh token expired; sign in again.",
            )
        )

        TargetSession.objects.create(
            target=TargetChoice.DJANGO_CMS,
            encrypted_auth_state=encrypt_auth_state({"cookies": [{"name": "sid", "value": "1"}]}),
            auth_status=AuthStatus.CONNECTED,
        )
        TargetSession.objects.create(
            target=TargetChoice.JSON_API,
            encrypted_auth_state=encrypt_auth_state(
                {"accessToken": "old-access", "refreshToken": "old-refresh", "organizationId": "org-ffw"}
            ),
            auth_status=AuthStatus.CONNECTED,
            token_expires_at=timezone.now() - timedelta(minutes=5),
        )
        TargetSession.objects.create(
            target=TargetChoice.JSON_API_JUGEND,
            encrypted_auth_state=encrypt_auth_state(
                {"accessToken": "old-jugend", "refreshToken": "expired-refresh", "organizationId": "org-jf"}
            ),
            auth_status=AuthStatus.CONNECTED,
            token_expires_at=timezone.now() - timedelta(minutes=5),
        )

        adapters = {
            TargetChoice.DJANGO_CMS: cms_adapter,
            TargetChoice.JSON_API: api_adapter,
            TargetChoice.JSON_API_JUGEND: jugend_adapter,
        }

        self.client.force_login(self.user)
        with patch("syncer.services.get_adapter", side_effect=lambda t: adapters[t]):
            resp = self.client.get(reverse("connections"))

        self.assertEqual(resp.status_code, 200)
        cms_adapter.refresh_auth.assert_not_called()
        api_adapter.refresh_auth.assert_called_once()
        jugend_adapter.refresh_auth.assert_called_once()

        ffw_session = TargetSession.objects.get(target=TargetChoice.JSON_API)
        self.assertEqual(ffw_session.auth_status, AuthStatus.CONNECTED)
        self.assertEqual(ffw_session.last_error, "")
        self.assertEqual(decrypt_auth_state(ffw_session.encrypted_auth_state)["accessToken"], "new-access-ffw")
        self.assertGreater(ffw_session.token_expires_at, timezone.now())

        jf_session = TargetSession.objects.get(target=TargetChoice.JSON_API_JUGEND)
        self.assertEqual(jf_session.auth_status, AuthStatus.EXPIRED)
        self.assertIn("Refresh token expired", jf_session.last_error)
        self.assertContains(resp, "Refresh token expired; sign in again.")


class AppVersionTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="versiontester", password="secret")

    def test_header_renders_app_version_when_authenticated(self):
        self.client.force_login(self.user)
        with override_settings(APP_VERSION="1.4.2"):
            resp = self.client.get(reverse("appointments_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '<span class="brand-version" title="Release version">1.4.2</span>', html=True)

    def test_read_app_version_precedence(self):
        import os
        import tempfile
        from pathlib import Path

        from terminator_project import settings as project_settings

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_base = Path(tmpdir)
            with patch.object(project_settings, "BASE_DIR", tmp_base):
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("APP_VERSION", None)
                    self.assertEqual(project_settings._read_app_version(), "dev")

                    (tmp_base / "VERSION").write_text("2.0.0\n", encoding="utf-8")
                    self.assertEqual(project_settings._read_app_version(), "2.0.0")

                    os.environ["APP_VERSION"] = "2.1.0"
                    self.assertEqual(project_settings._read_app_version(), "2.1.0")
