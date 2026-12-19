"""Tests for image URL resolution, local caching, hashing, media serving, and adapter uploads."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone as dt_timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse

from syncer.adapters.django_cms import DjangoCmsAdapter
from syncer.adapters.json_api import JsonApiAdapter
from syncer.crypto import encrypt_auth_state
from syncer.hashing import build_payload
from syncer.images import (
    download_image_for_owner,
    extract_filer_id,
    extract_media_url_from_filer_html,
)
from syncer.models import (
    Appointment,
    AuthStatus,
    EventProfile,
    TargetChoice,
    TargetSession,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"

FILER_CHANGE_HTML = """
<html><body>
  <img src="/media/filer_public_thumbnails/filer_public/aa/bb/thumb.png__100x100.png" />
  <a href="/media/filer_public/e8/82/stammtisch.png">Original</a>
</body></html>
"""


class ImageHelperAndDownloadTests(TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)

    def test_extract_filer_id_and_html_media_url(self):
        self.assertEqual(
            extract_filer_id("https://www.feuerwehr-karlshuld.de/admin/filer/image/1204/change/"),
            "1204",
        )
        self.assertEqual(
            extract_filer_id("https://www.feuerwehr-karlshuld.de/media/filer_public/a/b/img.png"),
            "",
        )
        media_url = extract_media_url_from_filer_html(
            FILER_CHANGE_HTML, "https://www.feuerwehr-karlshuld.de"
        )
        self.assertEqual(
            media_url,
            "https://www.feuerwehr-karlshuld.de/media/filer_public/e8/82/stammtisch.png",
        )

    def test_download_direct_media_url_for_profile(self):
        with override_settings(MEDIA_ROOT=Path(self.tmp_dir.name)):
            profile = EventProfile.objects.create(
                name="Stammtisch",
                image_url="https://www.feuerwehr-karlshuld.de/media/filer_public/e8/82/stammtisch.png",
            )
            transport = httpx.MockTransport(
                lambda req: httpx.Response(
                    200, content=PNG_BYTES, headers={"Content-Type": "image/png"}
                )
            )
            ok, msg = download_image_for_owner(profile, transport=transport)
            self.assertTrue(ok, msg)
            profile.refresh_from_db()
            self.assertTrue(bool(profile.image_file))
            self.assertTrue(os.path.isfile(profile.image_file.path))
            self.assertEqual(len(profile.image_sha256), 64)

    def test_download_filer_admin_url_scrapes_and_caches(self):
        key = Fernet.generate_key().decode()
        with override_settings(
            MEDIA_ROOT=Path(self.tmp_dir.name),
            COOKIE_ENCRYPTION_KEY=key,
            TARGET_DJANGO_CMS_BASE_URL="https://cms.example.test",
        ):
            TargetSession.objects.create(
                target=TargetChoice.DJANGO_CMS,
                auth_status=AuthStatus.CONNECTED,
                encrypted_auth_state=encrypt_auth_state(
                    {"cookies": [{"name": "sessionid", "value": "abc", "domain": "", "path": "/"}]}
                ),
            )
            profile = EventProfile.objects.create(
                name="Filer Profile",
                image_url="https://cms.example.test/admin/filer/image/1204/change/",
            )

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/admin/filer/image/1204/change/":
                    return httpx.Response(200, text=FILER_CHANGE_HTML)
                if request.url.path == "/media/filer_public/e8/82/stammtisch.png":
                    return httpx.Response(
                        200, content=PNG_BYTES, headers={"Content-Type": "image/png"}
                    )
                return httpx.Response(404)

            ok, msg = download_image_for_owner(
                profile, transport=httpx.MockTransport(handler)
            )
            self.assertTrue(ok, msg)
            profile.refresh_from_db()
            self.assertEqual(profile.django_cms_filer_id, "1204")
            self.assertTrue(profile.image_file.name.endswith("stammtisch.png"))
            self.assertEqual(len(profile.image_sha256), 64)


class ImageResolutionAndHashingTests(TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)

    def test_profile_and_override_resolution_affect_hash(self):
        with override_settings(MEDIA_ROOT=Path(self.tmp_dir.name)):
            profile = EventProfile.objects.create(
                name="Übung",
                django_cms_filer_id="1201",
                image_text="Profile caption",
                image_sha256="a" * 64,
            )
            appt = Appointment.objects.create(
                google_event_id="evt-img-1",
                profile=profile,
                title="Monatsübung",
                start_at=datetime(2027, 5, 10, 18, 0, tzinfo=dt_timezone.utc),
            )
            p1_cms = build_payload(appt, TargetChoice.DJANGO_CMS)
            p1_api = build_payload(appt, TargetChoice.JSON_API)
            self.assertEqual(p1_cms.django_cms_filer_id, "1201")
            self.assertEqual(p1_cms.image_text, "Profile caption")

            # Override image on appointment
            appt.override_django_cms_filer_id = "1204"
            appt.override_image_sha256 = "b" * 64
            appt.save()

            p2_cms = build_payload(appt, TargetChoice.DJANGO_CMS)
            p2_api = build_payload(appt, TargetChoice.JSON_API)
            self.assertEqual(p2_cms.django_cms_filer_id, "1204")
            self.assertNotEqual(p1_cms.payload_hash(), p2_cms.payload_hash())
            self.assertNotEqual(p1_api.payload_hash(), p2_api.payload_hash())


class AdapterImageUploadTests(TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)

    def test_django_cms_sends_filer_id_and_caption(self):
        with override_settings(MEDIA_ROOT=Path(self.tmp_dir.name)):
            profile = EventProfile.objects.create(
                name="With Filer",
                django_cms_filer_id="1201",
                image_text="Stammtisch Bild",
            )
            appt = Appointment.objects.create(
                google_event_id="evt-cms-img",
                profile=profile,
                title="Stammtisch",
                start_at=datetime(2027, 5, 10, 18, 0, tzinfo=dt_timezone.utc),
            )
            payload = build_payload(appt, TargetChoice.DJANGO_CMS)
            posted = {}

            def handler(request: httpx.Request) -> httpx.Response:
                if request.method == "GET" and "/add/" in request.url.path:
                    return httpx.Response(
                        200,
                        text='<form id="termin_form"><input type="hidden" name="csrfmiddlewaretoken" value="tok"><input name="image" value=""><input name="image_text" value=""></form>',
                    )
                if request.method == "POST" and "/add/" in request.url.path:
                    from urllib.parse import parse_qs

                    posted["data"] = parse_qs(request.content.decode())
                    return httpx.Response(
                        302, headers={"location": "/admin/termine/termin/777/change/"}
                    )
                return httpx.Response(404)

            adapter = DjangoCmsAdapter(
                base_url="https://cms.example.test",
                transport=httpx.MockTransport(handler),
            )
            res = adapter.create(
                {"cookies": [{"name": "sessionid", "value": "x", "domain": "", "path": "/"}]},
                payload,
            )
            self.assertTrue(res.ok, res.error)
            self.assertEqual(res.remote_id, "777")
            self.assertEqual(posted["data"]["image"], ["1201"])
            self.assertEqual(posted["data"]["image_text"], ["Stammtisch Bild"])

    def test_json_api_uploads_file_and_links_attachment(self):
        with override_settings(MEDIA_ROOT=Path(self.tmp_dir.name)):
            profile = EventProfile.objects.create(
                name="With Image",
                image_sha256="c" * 64,
            )
            profile.image_file.save("stammtisch.png", ContentFile(PNG_BYTES), save=True)
            appt = Appointment.objects.create(
                google_event_id="evt-api-img",
                profile=profile,
                title="Stammtisch",
                start_at=datetime(2027, 5, 10, 18, 0, tzinfo=dt_timezone.utc),
            )
            payload = build_payload(appt, TargetChoice.JSON_API)
            calls = []

            def handler(request: httpx.Request) -> httpx.Response:
                calls.append((request.method, request.url.path))
                if request.method == "POST" and request.url.path == "/posts/":
                    body = json.loads(request.content.decode())
                    return httpx.Response(200, json={"id": body["id"]})
                if request.method == "POST" and request.url.path == "/files/":
                    self.assertIn(b"stammtisch.png", request.content)
                    return httpx.Response(
                        200,
                        text="https://heimatinfo.blob.core.windows.net/public/abc.png",
                    )
                if request.method == "POST" and request.url.path == "/attachments/":
                    att = json.loads(request.content.decode())
                    self.assertEqual(att["type"], "Picture")
                    self.assertEqual(att["filename"], "stammtisch.png")
                    self.assertEqual(
                        att["url"],
                        "https://heimatinfo.blob.core.windows.net/public/abc.png",
                    )
                    return httpx.Response(200, json={"id": "att-99", **att})
                return httpx.Response(404)

            adapter = JsonApiAdapter(
                base_url="https://api.example.test",
                origin="https://web.example.test",
                transport=httpx.MockTransport(handler),
            )
            res = adapter.create(
                {"accessToken": "tok", "organizationId": "org-1"},
                payload,
            )
            self.assertTrue(res.ok, res.error)
            self.assertEqual(
                calls,
                [
                    ("POST", "/posts/"),
                    ("POST", "/files/"),
                    ("POST", "/attachments/"),
                ],
            )


class ServeMediaViewTests(TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.user = User.objects.create_user(username="admin", password="pw")

    def test_media_requires_login_and_serves_cached_file(self):
        with override_settings(MEDIA_ROOT=Path(self.tmp_dir.name)):
            profile = EventProfile.objects.create(name="Media Test")
            profile.image_file.save("test.png", ContentFile(PNG_BYTES), save=True)
            url = reverse("serve_media", args=[profile.image_file.name])

            anon_resp = self.client.get(url)
            self.assertEqual(anon_resp.status_code, 302)

            self.client.force_login(self.user)
            auth_resp = self.client.get(url)
            self.assertEqual(auth_resp.status_code, 200)
            body = b"".join(auth_resp.streaming_content)
            self.assertEqual(body, PNG_BYTES)
