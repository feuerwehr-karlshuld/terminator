"""Management command for explicit CLI sync of pending/out-of-sync eligible appointments."""
from datetime import datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from syncer.models import Appointment
from syncer.services import sync_appointments_batch


class Command(BaseCommand):
    help = "Explicitly sync all eligible pending/out-of-sync appointments to connected targets."

    def handle(self, *args, **options) -> None:
        local_tz = ZoneInfo(settings.TIME_ZONE)
        today_local = timezone.localtime(timezone.now(), local_tz).date()
        window_start = today_local - timedelta(days=settings.SYNC_PAST_DAYS)
        window_start_utc = datetime.combine(
            window_start, time.min, tzinfo=local_tz
        ).astimezone(dt_timezone.utc)
        appointments = list(
            Appointment.objects.select_related("profile")
            .filter(
                start_at__gte=window_start_utc,
                sync_enabled=True,
                missing_from_source=False,
                source_status=Appointment.SOURCE_CONFIRMED,
            )
            .order_by("start_at", "title")
        )
        summary = sync_appointments_batch(appointments, only_needed=True)
        self.stdout.write(
            f"Sync finished: synced={summary.synced}, failed={summary.failed}, "
            f"skipped={summary.skipped}, aborted_targets={summary.aborted_targets}"
        )
        for err in summary.errors:
            self.stderr.write(self.style.ERROR(err))
        if summary.failed or summary.aborted_targets:
            raise CommandError("One or more target syncs failed or required re-authentication.")
