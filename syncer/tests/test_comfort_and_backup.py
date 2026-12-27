from __future__ import annotations

import json
import sqlite3
import tempfile
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import httpx
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from syncer.adapters.json_api import JsonApiAdapter
from syncer.backup import (
    BackupImportError,
    VERIFIED_DJANGO_MIGRATION,
    export_database_json,
    import_database_json,
    redownload_missing_images,
    upgrade_backup_payload,
)
from syncer.crypto import decrypt_auth_state, encrypt_auth_state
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
from syncer.services import (
    apply_auto_match_rules_to_unassigned,
    dismiss_pending_delete,
    sync_appointment_to_target,
)

User = get_user_model()


class ComfortAndBackupTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="tester", password="pw")
        self.client.force_login(self.user)
        self.now = timezone.now()

    def test_needs_sync_stat_matches_filter_and_no_profile_filter(self):
        prof = EventProfile.objects.create(name="Übung")
        Appointment.objects.create(
            google_event_id="g1",
            title="With Profile",
            profile=prof,
            start_at=self.now + timedelta(days=1),
            sync_enabled=True,
        )
        Appointment.objects.create(
            google_event_id="g2",
            title="No Profile",
            profile=None,
            start_at=self.now + timedelta(days=2),
            sync_enabled=True,
        )
        resp = self.client.get(reverse("appointments_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["stats"]["out_of_sync"], 2)

        resp_no_prof = self.client.get(reverse("appointments_list") + "?filter=no_profile")
        self.assertEqual(resp_no_prof.status_code, 200)
        self.assertEqual(len(resp_no_prof.context["rows"]), 1)
        self.assertEqual(resp_no_prof.context["rows"][0]["appointment"].google_event_id, "g2")

        resp_prof = self.client.get(reverse("appointments_list") + f"?profile={prof.pk}")
        self.assertEqual(len(resp_prof.context["rows"]), 1)
        self.assertEqual(resp_prof.context["rows"][0]["appointment"].google_event_id, "g1")

    def test_session_local_expiry_and_remote_url(self):
        session = TargetSession.objects.create(
            target=TargetChoice.JSON_API,
            auth_status=AuthStatus.CONNECTED,
            token_expires_at=self.now - timedelta(minutes=5),
        )
        self.assertTrue(session.is_token_expired_locally)
        self.assertEqual(session.effective_auth_status, AuthStatus.EXPIRED)
        self.assertEqual(session.effective_auth_status_display, "Token expired")

        appt = Appointment.objects.create(
            google_event_id="g-url",
            title="Test",
            start_at=self.now + timedelta(days=1),
        )
        st = TargetSyncState.objects.create(
            appointment=appt,
            target=TargetChoice.DJANGO_CMS,
            remote_id="42",
            status=SyncStatus.SYNCED,
        )
        self.assertTrue(st.remote_url.endswith("/admin/calendar/termin/42/change/"))

    def test_apply_auto_match_rules_and_dismiss_pending_delete(self):
        EventProfile.objects.create(
            name="Jugendübung",
            match_mode=MatchMode.CONTAINS,
            match_pattern="Jugend",
        )
        a1 = Appointment.objects.create(
            google_event_id="g-j1",
            title="Jugendübung März",
            start_at=self.now + timedelta(days=1),
        )
        a2 = Appointment.objects.create(
            google_event_id="g-other",
            title="Vorstand",
            start_at=self.now + timedelta(days=2),
        )
        matched, _ = apply_auto_match_rules_to_unassigned()
        self.assertEqual(matched, 1)
        a1.refresh_from_db()
        a2.refresh_from_db()
        self.assertIsNotNone(a1.profile)
        self.assertIsNone(a2.profile)

        st_local = TargetSyncState.objects.create(
            appointment=a1,
            target=TargetChoice.DJANGO_CMS,
            status=SyncStatus.PENDING_DELETE,
            remote_id="",
        )
        st_remote = TargetSyncState.objects.create(
            appointment=a2,
            target=TargetChoice.DJANGO_CMS,
            status=SyncStatus.PENDING_DELETE,
            remote_id="99",
        )
        cleared, skipped = dismiss_pending_delete([a1, a2])
        self.assertEqual(cleared, 1)
        self.assertEqual(skipped, 1)
        st_local.refresh_from_db()
        st_remote.refresh_from_db()
        self.assertEqual(st_local.status, SyncStatus.PENDING)
        self.assertEqual(st_remote.status, SyncStatus.PENDING_DELETE)

    @override_settings(COOKIE_ENCRYPTION_KEY="MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=")
    def test_json_api_refresh_auth_and_auto_refresh_on_sync(self):
        # Build a fake JWT with future exp
        import base64

        payload_b64 = base64.urlsafe_b64encode(
            json.dumps({"exp": int((self.now + timedelta(minutes=30)).timestamp())}).encode()
        ).decode().rstrip("=")
        new_jwt = f"hdr.{payload_b64}.sig"

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/users/refresh":
                return httpx.Response(
                    200,
                    json={
                        "accessToken": new_jwt,
                        "refreshToken": "new-refresh-tok",
                        "refreshTokenValidUntil": (self.now + timedelta(days=30)).isoformat(),
                    },
                )
            if request.url.path == "/posts/" and request.method == "POST":
                return httpx.Response(200, json={"id": "post-123"})
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        adapter = JsonApiAdapter(
            target=TargetChoice.JSON_API,
            refresh_path="/users/refresh",
            transport=transport,
        )

        TargetSession.objects.create(
            target=TargetChoice.JSON_API,
            encrypted_auth_state=encrypt_auth_state(
                {
                    "accessToken": "old-expired",
                    "refreshToken": "old-refresh",
                    "refreshTokenValidUntil": (self.now + timedelta(days=10)).isoformat(),
                    "organizationId": "org-1",
                    "userId": "user-1",
                }
            ),
            auth_status=AuthStatus.CONNECTED,
            token_expires_at=self.now - timedelta(minutes=1),
        )
        appt = Appointment.objects.create(
            google_event_id="g-ref",
            title="Refresh Sync Test",
            start_at=self.now + timedelta(days=1),
        )
        with patch("syncer.services.get_adapter", return_value=adapter):
            ok, msg, auth_expired = sync_appointment_to_target(appt, TargetChoice.JSON_API)

        self.assertTrue(ok, msg)
        self.assertFalse(auth_expired)
        session = TargetSession.objects.get(target=TargetChoice.JSON_API)
        decrypted = decrypt_auth_state(session.encrypted_auth_state)
        self.assertEqual(decrypted["accessToken"], new_jwt)
        self.assertEqual(decrypted["refreshToken"], "new-refresh-tok")

    @override_settings(COOKIE_ENCRYPTION_KEY="MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=")
    def test_json_api_default_refresh_token_path_endpoint(self):
        import base64

        payload_b64 = base64.urlsafe_b64encode(
            json.dumps({"exp": int((self.now + timedelta(minutes=30)).timestamp())}).encode()
        ).decode().rstrip("=")
        new_jwt = f"hdr.{payload_b64}.sig"
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["path"] = request.url.path
            seen["method"] = request.method
            seen["body"] = request.content
            if request.url.path == "/appuserauthentication/refresh-tokens/old-refresh-uuid/refresh":
                return httpx.Response(
                    200,
                    json={
                        "userId": "user-1",
                        "organizationIds": ["org-1"],
                        "favoriteOrganizationId": None,
                        "type": "Success",
                        "accessToken": new_jwt,
                        "refreshToken": "rotated-refresh-uuid",
                        "refreshTokenValidUntil": (self.now + timedelta(days=30)).isoformat(),
                    },
                )
            return httpx.Response(404)

        adapter = JsonApiAdapter(
            target=TargetChoice.JSON_API,
            transport=httpx.MockTransport(handler),
        )
        res = adapter.refresh_auth(
            {
                "accessToken": "old-expired",
                "refreshToken": "old-refresh-uuid",
                "refreshTokenValidUntil": (self.now + timedelta(days=10)).isoformat(),
                "organizationId": "org-1",
                "userId": "user-1",
            }
        )
        self.assertIsNotNone(res)
        self.assertTrue(res.ok, res.error)
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(
            seen["path"],
            "/appuserauthentication/refresh-tokens/old-refresh-uuid/refresh",
        )
        self.assertEqual(seen["body"], b"")
        self.assertEqual(res.auth_state["accessToken"], new_jwt)
        self.assertEqual(res.auth_state["refreshToken"], "rotated-refresh-uuid")

    def test_export_and_split_import_modes(self):
        p1 = EventProfile.objects.create(
            name="Profile A",
            override_title="Title A",
            subtitle="Sub A",
            image_url="https://www.feuerwehr-karlshuld.de/admin/filer/image/12/change/",
            django_cms_filer_id="12",
        )
        p2 = EventProfile.objects.create(name="Profile B", subtitle="Sub B")
        a1 = Appointment.objects.create(
            google_event_id="g-exp-1",
            title="Event 1",
            profile=p1,
            start_at=self.now + timedelta(days=1),
        )
        TargetSyncState.objects.create(
            appointment=a1,
            target=TargetChoice.DJANGO_CMS,
            remote_id="555",
            status=SyncStatus.SYNCED,
        )

        exported = export_database_json()
        self.assertEqual(exported["version"], 1)
        self.assertEqual(exported["django_migration"], VERIFIED_DJANGO_MIGRATION)
        self.assertEqual(len(exported["profiles"]), 2)
        self.assertEqual(len(exported["appointments"]), 1)
        self.assertEqual(len(exported["sync_states"]), 1)

        # Modify local DB: add local-only profile & appointment, change Profile A
        p1.override_title = "Local Title Modified"
        p1.subtitle = "Local Modified"
        p1.save()
        EventProfile.objects.create(name="Local Only Profile", subtitle="Keep me")
        Appointment.objects.create(
            google_event_id="g-local-only",
            title="Local Only Event",
            start_at=self.now + timedelta(days=5),
        )
        p2.delete()

        # 1) Import only profiles: updates Profile A, adds Profile B, keeps Local Only Profile & Local Only Event
        res_prof = import_database_json(exported, mode="profiles_only")
        self.assertEqual(res_prof.profiles_updated, 1)
        self.assertEqual(res_prof.profiles_created, 1)
        self.assertEqual(EventProfile.objects.get(name="Profile A").override_title, "Title A")
        self.assertEqual(EventProfile.objects.get(name="Profile A").subtitle, "Sub A")
        self.assertTrue(EventProfile.objects.filter(name="Profile B").exists())
        self.assertTrue(EventProfile.objects.filter(name="Local Only Profile").exists())
        self.assertTrue(Appointment.objects.filter(google_event_id="g-local-only").exists())

        # 2) Import everything (replace_all): drops Local Only Profile & Local Only Event
        res_all = import_database_json(exported, mode="replace_all")
        self.assertEqual(res_all.profiles_created, 2)
        self.assertEqual(res_all.appointments_imported, 1)
        self.assertEqual(res_all.sync_states_imported, 1)
        self.assertFalse(EventProfile.objects.filter(name="Local Only Profile").exists())
        self.assertFalse(Appointment.objects.filter(google_event_id="g-local-only").exists())
        self.assertEqual(
            TargetSyncState.objects.get(appointment__google_event_id="g-exp-1").remote_id,
            "555",
        )

    def test_data_management_views(self):
        EventProfile.objects.create(name="View Prof")
        resp = self.client.get(reverse("data_management"))
        self.assertEqual(resp.status_code, 200)

        exp_resp = self.client.get(reverse("export_data"))
        self.assertEqual(exp_resp.status_code, 200)
        payload = json.loads(exp_resp.content.decode("utf-8"))
        self.assertEqual(len(payload["profiles"]), 1)

        upload = SimpleUploadedFile(
            "backup.json",
            json.dumps(payload).encode("utf-8"),
            content_type="application/json",
        )
        imp_resp = self.client.post(
            reverse("import_data"),
            {"import_mode": "profiles_only", "backup_file": upload},
        )
        self.assertEqual(imp_resp.status_code, 302)

    def test_redownload_missing_images_when_file_deleted_from_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                prof = EventProfile.objects.create(
                    name="Img Prof",
                    image_url="https://www.feuerwehr-karlshuld.de/admin/filer/image/77/change/",
                    django_cms_filer_id="77",
                )
                prof.image_file.save("test.png", ContentFile(b"old"), save=True)
                # Delete file on disk to simulate missing /data/media/
                Path(prof.image_file.path).unlink()
                self.assertFalse(prof.has_cached_image)

                with patch(
                    "syncer.backup.download_image_for_owner", return_value=(True, "ok")
                ) as mock_dl:
                    res = redownload_missing_images()
                    self.assertEqual(res.downloaded, 1)
                    mock_dl.assert_called_once()

    def test_backup_db_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_db = Path(tmp) / "src.sqlite3"
            conn = sqlite3.connect(str(src_db))
            conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY, val TEXT)")
            conn.execute("INSERT INTO demo (val) VALUES ('ok')")
            conn.commit()
            conn.close()

            out_file = Path(tmp) / "snap.sqlite3"
            with override_settings(
                DATABASES={
                    "default": {
                        "ENGINE": "django.db.backends.sqlite3",
                        "NAME": str(src_db),
                    }
                }
            ):
                call_command("backup_db", output=str(out_file))
            self.assertTrue(out_file.is_file())
            conn = sqlite3.connect(str(out_file))
            try:
                rows = conn.execute("SELECT val FROM demo").fetchall()
                self.assertEqual(rows, [("ok",)])
            finally:
                conn.close()

    def test_backup_migration_guard(self):
        from django.db.migrations.loader import MigrationLoader

        loader = MigrationLoader(None, ignore_no_migrations=True)
        leaf_nodes = loader.graph.leaf_nodes("syncer")
        self.assertEqual(len(leaf_nodes), 1)
        latest_migration = leaf_nodes[0][1]
        self.assertEqual(
            latest_migration,
            VERIFIED_DJANGO_MIGRATION,
            "New Django migration detected! Update syncer/backup.py "
            "(bump EXPORT_SCHEMA_VERSION + add MIGRATORS entry if needed, "
            "and update VERIFIED_DJANGO_MIGRATION).",
        )

    def test_upgrade_backup_payload_sequential_and_rejects_newer_version(self):
        def up_1_to_2(d):
            d = dict(d)
            d["profiles"] = [
                {**p, "new_field": p.get("subtitle", "")} for p in d.get("profiles", [])
            ]
            return d

        def up_2_to_3(d):
            d = dict(d)
            d["extra"] = "v3"
            return d

        migrators = {1: up_1_to_2, 2: up_2_to_3}
        raw = {
            "version": 1,
            "profiles": [{"name": "P1", "subtitle": "Hello"}],
            "appointments": [],
            "sync_states": [],
        }
        upgraded, orig_ver = upgrade_backup_payload(
            raw, target_version=3, migrators=migrators
        )
        self.assertEqual(orig_ver, 1)
        self.assertEqual(upgraded["version"], 3)
        self.assertEqual(upgraded["extra"], "v3")
        self.assertEqual(upgraded["profiles"][0]["new_field"], "Hello")
        self.assertEqual(raw["version"], 1)  # input not mutated

        with self.assertRaises(BackupImportError):
            upgrade_backup_payload({"version": 99}, target_version=3, migrators=migrators)
