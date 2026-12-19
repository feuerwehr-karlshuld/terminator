from datetime import datetime, timezone as dt_timezone

from cryptography.fernet import Fernet
from django.test import TestCase, override_settings

from syncer.crypto import CryptoConfigError, decrypt_auth_state, encrypt_auth_state
from syncer.hashing import build_django_cms_slug, build_payload, render_description_html
from syncer.models import Appointment, EventProfile, TargetChoice
from syncer.redaction import redact_text


class CryptoTests(TestCase):
    def test_encrypt_decrypt_round_trip(self):
        key = Fernet.generate_key().decode()
        with override_settings(COOKIE_ENCRYPTION_KEY=key):
            payload = {"cookies": [{"name": "sessionid", "value": "abc", "domain": "example.test", "path": "/"}]}
            blob = encrypt_auth_state(payload)
            self.assertNotIn(b"sessionid", blob)
            self.assertEqual(decrypt_auth_state(blob), payload)

    def test_missing_key_raises(self):
        with override_settings(COOKIE_ENCRYPTION_KEY=""):
            with self.assertRaises(CryptoConfigError):
                encrypt_auth_state({"a": 1})

    def test_wrong_key_raises(self):
        key1 = Fernet.generate_key().decode()
        key2 = Fernet.generate_key().decode()
        with override_settings(COOKIE_ENCRYPTION_KEY=key1):
            blob = encrypt_auth_state({"token": "secret"})
        with override_settings(COOKIE_ENCRYPTION_KEY=key2):
            with self.assertRaises(CryptoConfigError):
                decrypt_auth_state(blob)


class RedactionTests(TestCase):
    def test_redacts_secrets_tokens_and_cookies(self):
        sample = (
            "Authorization: Bearer eyJhbGciOi.eyJzdWIiOi.sig123\n"
            "Set-Cookie: sessionid=supersecret; HttpOnly\n"
            "csrfmiddlewaretoken=csrf123456\n"
            "password=my-real-pass"
        )
        redacted = redact_text(sample, extra_secrets=("my-real-pass",))
        self.assertNotIn("eyJhbGciOi", redacted)
        self.assertNotIn("supersecret", redacted)
        self.assertNotIn("csrf123456", redacted)
        self.assertNotIn("my-real-pass", redacted)


class HashingTests(TestCase):
    def test_render_description_html_escapes_and_splits_paragraphs(self):
        html_out = render_description_html("Line 1\nLine 2\n\nSafe text")
        self.assertIn("<p>Line 1<br>\nLine 2</p>", html_out)
        self.assertIn("<p>Safe text</p>", html_out)
        
        # Test pass-through if HTML tags are detected (e.g. from TinyMCE)
        self.assertEqual(render_description_html("<p>Hello <strong>World</strong></p>"), "<p>Hello <strong>World</strong></p>")

    def test_german_slug_transliteration(self):
        dt = datetime(2026, 5, 12, 17, 0, tzinfo=dt_timezone.utc)
        slug = build_django_cms_slug("Monatsübung Gerätepflege", dt, all_day=False)
        self.assertEqual(slug, "monatsuebung-geraetepflege-2026-05-12")

    def test_payload_hash_changes_on_profile_and_override_changes(self):
        profile = EventProfile.objects.create(
            name="Monatsübung",
            text="Initial description",
            target_meta={"django_cms_tags": ["4"], "django_cms_pool": ["2"]},
        )
        appt = Appointment.objects.create(
            google_event_id="evt-1",
            profile=profile,
            title="Monatsübung",
            start_at=datetime(2026, 6, 1, 17, 0, tzinfo=dt_timezone.utc),
            end_at=datetime(2026, 6, 1, 19, 0, tzinfo=dt_timezone.utc),
        )
        h_cms_1 = build_payload(appt, TargetChoice.DJANGO_CMS).payload_hash()
        h_api_1 = build_payload(appt, TargetChoice.JSON_API).payload_hash()

        profile.target_meta = {"django_cms_tags": ["4", "5"], "django_cms_pool": ["2"]}
        profile.save()
        appt.refresh_from_db()

        h_cms_2 = build_payload(appt, TargetChoice.DJANGO_CMS).payload_hash()
        h_api_2 = build_payload(appt, TargetChoice.JSON_API).payload_hash()
        # Changing django_cms tags affects only django_cms hash
        self.assertNotEqual(h_cms_1, h_cms_2)
        self.assertEqual(h_api_1, h_api_2)

        appt.override_text = "Bring gear"
        appt.save()
        h_api_3 = build_payload(appt, TargetChoice.JSON_API).payload_hash()
        self.assertNotEqual(h_api_2, h_api_3)
