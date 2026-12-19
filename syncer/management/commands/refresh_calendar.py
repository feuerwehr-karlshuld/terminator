"""Management command to refresh appointments from Google Calendar (never pushes to targets)."""
from django.core.management.base import BaseCommand, CommandError

from syncer.gcal import GCalImportError, refresh_from_gcal


class Command(BaseCommand):
    help = "Refresh appointments from the configured Google Calendar .ics feed (local DB only)."

    def handle(self, *args, **options) -> None:
        try:
            res = refresh_from_gcal()
        except GCalImportError as exc:
            raise CommandError(str(exc)) from exc

        msg = (
            f"Refreshed Google Calendar: seen={res.total_seen}, created={res.created}, "
            f"updated={res.updated}, unchanged={res.unchanged}, "
            f"out_of_sync={res.marked_out_of_sync}, pending_delete={res.marked_pending_delete}"
        )
        if res.warning:
            self.stdout.write(self.style.WARNING(res.warning))
        self.stdout.write(self.style.SUCCESS(msg))
