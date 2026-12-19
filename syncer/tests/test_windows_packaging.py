"""Tests for Windows packaging, first-run .env generation, and --create-only initadmin."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from terminator_project.windows_service import ensure_env_file, main as windows_main


class InitAdminCreateOnlyTests(TestCase):
    def test_create_only_skips_when_superuser_exists(self) -> None:
        User = get_user_model()
        existing = User.objects.create_superuser(username="admin", email="", password="old-password")

        with patch.dict(os.environ, {"ADMIN_USERNAME": "admin", "ADMIN_PASSWORD": "new-password"}):
            call_command("initadmin", create_only=True)

        existing.refresh_from_db()
        self.assertTrue(existing.check_password("old-password"))
        self.assertFalse(existing.check_password("new-password"))

    def test_create_only_creates_when_no_superuser_exists(self) -> None:
        User = get_user_model()
        self.assertFalse(User.objects.filter(is_superuser=True).exists())

        with patch.dict(os.environ, {"ADMIN_USERNAME": "winadmin", "ADMIN_PASSWORD": "secret-password"}):
            call_command("initadmin", create_only=True)

        created = User.objects.get(username="winadmin")
        self.assertTrue(created.is_superuser)
        self.assertTrue(created.check_password("secret-password"))


class WindowsEnvSetupTests(TestCase):
    def test_ensure_env_file_generates_reverse_proxy_defaults_and_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            config = {
                "public_host": "terminator.feuerwehr-karlshuld.de",
                "port": 8000,
                "bind_host": "127.0.0.1",
                "behind_https_proxy": True,
                "gcal_ics_url": "https://example.org/calendar.ics",
            }

            created = ensure_env_file(data_dir, config)
            self.assertTrue(created)
            self.assertTrue((data_dir / "media").is_dir())
            self.assertTrue((data_dir / "logs").is_dir())

            env_text = (data_dir / ".env").read_text(encoding="utf-8")
            env_map = {}
            for line in env_text.splitlines():
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env_map[k] = v

            self.assertEqual(env_map["DATA_DIR"], str(data_dir))
            self.assertEqual(env_map["WAITRESS_HOST"], "127.0.0.1")
            self.assertEqual(env_map["WAITRESS_PORT"], "8000")
            self.assertEqual(env_map["USE_HTTPS_COOKIES"], "true")
            self.assertEqual(env_map["TRUST_PROXY_SSL_HEADER"], "true")
            self.assertEqual(
                env_map["ALLOWED_HOSTS"],
                "terminator.feuerwehr-karlshuld.de,localhost,127.0.0.1",
            )
            self.assertEqual(
                env_map["CSRF_TRUSTED_ORIGINS"],
                "https://terminator.feuerwehr-karlshuld.de,http://localhost:8000,http://127.0.0.1:8000",
            )
            self.assertEqual(env_map["GCAL_ICS_URL"], "https://example.org/calendar.ics")
            self.assertGreater(len(env_map["SECRET_KEY"]), 30)
            Fernet(env_map["COOKIE_ENCRYPTION_KEY"].encode("ascii"))

            # Idempotent: existing .env is preserved
            (data_dir / ".env").write_text("CUSTOM_MARKER=keep\n", encoding="utf-8")
            created_again = ensure_env_file(data_dir, config)
            self.assertFalse(created_again)
            self.assertEqual((data_dir / ".env").read_text(encoding="utf-8"), "CUSTOM_MARKER=keep\n")

    def test_init_env_cli_deletes_temp_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            data_dir = tmp_path / "data"
            config_file = tmp_path / "init.json"
            config_file.write_text(
                json.dumps(
                    {
                        "public_host": "terminator.test.local",
                        "port": 8080,
                        "bind_host": "127.0.0.1",
                        "behind_https_proxy": True,
                        "gcal_ics_url": "https://example.org/cal.ics",
                    }
                ),
                encoding="utf-8-sig",
            )

            with patch("terminator_project.windows_service.init_environment") as mock_init:
                rc = windows_main(
                    [
                        "--init-env",
                        "--data-dir",
                        str(data_dir),
                        "--config-file",
                        str(config_file),
                    ]
                )

            self.assertEqual(rc, 0)
            self.assertFalse(config_file.exists())
            mock_init.assert_called_once()
