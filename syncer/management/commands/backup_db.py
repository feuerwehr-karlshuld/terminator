"""Safely snapshot the SQLite database (including WAL changes) using sqlite3.backup."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone


class Command(BaseCommand):
    help = "Create a consistent online backup of the SQLite database."

    def add_arguments(self, parser):
        parser.add_argument(
            "--output",
            "-o",
            help="Destination file path (defaults to DATA_DIR/backups/db-YYYYMMDD-HHMMSS.sqlite3).",
        )

    def handle(self, *args, **options):
        db_cfg = settings.DATABASES["default"]
        if db_cfg.get("ENGINE") != "django.db.backends.sqlite3":
            raise CommandError("backup_db only supports SQLite databases.")

        src_path = Path(db_cfg["NAME"])
        if not src_path.is_file():
            raise CommandError(f"Source database not found: {src_path}")

        raw_out = options.get("output")
        if raw_out:
            dest_path = Path(raw_out)
        else:
            stamp = timezone.localtime(timezone.now()).strftime("%Y%m%d-%H%M%S")
            dest_path = Path(settings.DATA_DIR) / "backups" / f"db-{stamp}.sqlite3"

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
        if tmp_path.exists():
            tmp_path.unlink()

        src_conn = sqlite3.connect(str(src_path))
        dst_conn = sqlite3.connect(str(tmp_path))
        try:
            with dst_conn:
                src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        os.replace(tmp_path, dest_path)
        self.stdout.write(self.style.SUCCESS(f"Database backed up to {dest_path}"))
