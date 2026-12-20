"""Google Calendar public .ics ingestion using icalendar + recurring-ical-events."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

import httpx
import icalendar
import recurring_ical_events
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .hashing import build_payload
from .models import Appointment, EventProfile, SyncStatus, TargetChoice, TargetSyncState

logger = logging.getLogger(__name__)


class GCalImportError(RuntimeError):
    """Raised when fetching or parsing the Google Calendar feed fails."""


@dataclass
class GCalRefreshResult:
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    marked_pending_delete: int = 0
    marked_out_of_sync: int = 0
    total_seen: int = 0
    warning: str = ""


def _local_tz() -> ZoneInfo:
    return ZoneInfo(settings.TIME_ZONE)


def _to_utc_datetime(value, local_tz: ZoneInfo) -> tuple[datetime, bool]:
    """Convert an iCalendar date or datetime to a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=local_tz)
        return value.astimezone(dt_timezone.utc), False
    if isinstance(value, date):
        dt_local = datetime.combine(value, time.min, tzinfo=local_tz)
        return dt_local.astimezone(dt_timezone.utc), True
    raise GCalImportError(f"Unsupported iCalendar date value type: {type(value).__name__}")


def _instance_key(value, local_tz: ZoneInfo) -> str:
    if isinstance(value, datetime):
        dt_utc, _ = _to_utc_datetime(value, local_tz)
        return dt_utc.strftime("%Y%m%dT%H%M%SZ")
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    return str(value)


def _collect_recurring_uids(cal: icalendar.Calendar) -> set[str]:
    recurring: set[str] = set()
    for component in cal.walk("VEVENT"):
        uid = str(component.get("UID", "")).strip()
        if not uid:
            continue
        if (
            component.get("RRULE") is not None
            or component.get("RDATE") is not None
            or component.get("RECURRENCE-ID") is not None
        ):
            recurring.add(uid)
    return recurring


def fetch_ics_bytes(url: str | None = None, timeout: int | None = None) -> bytes:
    feed_url = (url or settings.GCAL_ICS_URL or "").strip()
    if not feed_url:
        raise GCalImportError("GCAL_ICS_URL is not configured.")
    req_timeout = timeout if timeout is not None else settings.GCAL_TIMEOUT_SECONDS
    try:
        with httpx.Client(timeout=req_timeout, follow_redirects=True) as client:
            resp = client.get(feed_url)
            resp.raise_for_status()
            return resp.content
    except httpx.HTTPError as exc:
        raise GCalImportError(f"Failed to fetch Google Calendar feed: {exc}") from exc


def parse_ics_events(
    ics_bytes: bytes,
    *,
    window_start_date: date,
    window_end_date: date,
) -> list[dict]:
    """Parse and expand .ics bytes into normalized event dictionaries."""
    local_tz = _local_tz()
    try:
        cal = icalendar.Calendar.from_ical(ics_bytes)
    except Exception as exc:
        raise GCalImportError(f"Failed to parse .ics calendar data: {exc}") from exc

    recurring_uids = _collect_recurring_uids(cal)
    start_bound = datetime.combine(window_start_date, time.min, tzinfo=local_tz)
    end_bound = datetime.combine(window_end_date, time(23, 59, 59), tzinfo=local_tz)

    try:
        expanded = recurring_ical_events.of(cal).between(start_bound, end_bound)
    except Exception as exc:
        raise GCalImportError(f"Failed to expand recurring calendar events: {exc}") from exc

    events: list[dict] = []
    seen_ids: set[str] = set()
    for component in expanded:
        uid = str(component.get("UID", "")).strip()
        if not uid:
            continue
        dtstart_prop = component.get("DTSTART")
        if dtstart_prop is None:
            continue
        start_raw = dtstart_prop.dt
        start_at, all_day = _to_utc_datetime(start_raw, local_tz)

        end_at: datetime | None = None
        dtend_prop = component.get("DTEND")
        if dtend_prop is not None:
            end_raw = dtend_prop.dt
            if all_day and isinstance(end_raw, date) and not isinstance(end_raw, datetime):
                # iCal DTEND is exclusive for all-day DATE values.
                inclusive_end = end_raw - timedelta(days=1)
                if inclusive_end > start_raw:
                    end_at, _ = _to_utc_datetime(inclusive_end, local_tz)
            else:
                end_at, _ = _to_utc_datetime(end_raw, local_tz)
        elif not all_day:
            duration_prop = component.get("DURATION")
            if duration_prop is not None and isinstance(duration_prop.dt, timedelta):
                end_at = start_at + duration_prop.dt

        is_recurring = uid in recurring_uids
        if is_recurring:
            rec_id_prop = component.get("RECURRENCE-ID")
            key_source = rec_id_prop.dt if rec_id_prop is not None else start_raw
            google_event_id = f"{uid}__{_instance_key(key_source, local_tz)}"
            recurring_event_id = uid
        else:
            google_event_id = uid
            recurring_event_id = ""

        # Deduplicate defensively if Google emits duplicate VEVENT entries.
        if google_event_id in seen_ids:
            continue
        seen_ids.add(google_event_id)

        raw_status = str(component.get("STATUS", "CONFIRMED")).strip().upper()
        source_status = (
            Appointment.SOURCE_CANCELLED
            if raw_status == "CANCELLED"
            else Appointment.SOURCE_CONFIRMED
        )

        title = str(component.get("SUMMARY", "")).strip() or "(Untitled event)"
        location = str(component.get("LOCATION", "")).strip()
        description = str(component.get("DESCRIPTION", "")).strip()

        events.append(
            {
                "google_event_id": google_event_id[:255],
                "recurring_event_id": recurring_event_id[:255],
                "title": title[:255],
                "start_at": start_at,
                "end_at": end_at,
                "all_day": all_day,
                "location": location[:255],
                "google_description": description,
                "source_status": source_status,
            }
        )

    return events


def _auto_assign_profile(
    *,
    title: str,
    recurring_event_id: str,
    profiles: list[EventProfile],
    series_defaults: dict[str, EventProfile],
) -> EventProfile | None:
    if recurring_event_id and recurring_event_id in series_defaults:
        return series_defaults[recurring_event_id]
    for profile in profiles:
        if profile.matches_title(title):
            return profile
    return None


def update_drift_states(appointment: Appointment) -> int:
    """Recompute per-target payload hashes and flip drifted synced states to out_of_sync."""
    changed = 0
    for target in TargetChoice.values:
        state = TargetSyncState.objects.filter(appointment=appointment, target=target).first()
        if not state or not state.remote_id:
            continue
        if state.status == SyncStatus.PENDING_DELETE:
            continue
        current_hash = build_payload(appointment, target).payload_hash()
        if state.last_synced_hash and state.last_synced_hash != current_hash:
            if state.status != SyncStatus.OUT_OF_SYNC:
                state.status = SyncStatus.OUT_OF_SYNC
                state.save(update_fields=["status"])
                changed += 1
        elif state.last_synced_hash == current_hash and state.status == SyncStatus.OUT_OF_SYNC:
            state.status = SyncStatus.SYNCED
            state.save(update_fields=["status"])
    return changed


def refresh_from_ics_bytes(
    ics_bytes: bytes,
    *,
    now: datetime | None = None,
) -> GCalRefreshResult:
    """Upsert parsed .ics events into SQLite without pushing anything to targets."""
    now = now or timezone.now()
    today_local = timezone.localtime(now).date()
    window_start = today_local - timedelta(days=settings.SYNC_PAST_DAYS)
    window_end = today_local + timedelta(days=settings.SYNC_FUTURE_DAYS)

    parsed_events = parse_ics_events(
        ics_bytes, window_start_date=window_start, window_end_date=window_end
    )
    result = GCalRefreshResult(total_seen=len(parsed_events))

    profiles = list(EventProfile.objects.all().order_by("name"))
    series_defaults: dict[str, EventProfile] = {}
    for appt in (
        Appointment.objects.exclude(recurring_event_id="")
        .filter(profile__isnull=False, profile__is_default_for_series=True)
        .select_related("profile")
    ):
        series_defaults.setdefault(appt.recurring_event_id, appt.profile)

    seen_ids: set[str] = set()

    with transaction.atomic():
        for data in parsed_events:
            gid = data["google_event_id"]
            seen_ids.add(gid)
            existing = Appointment.objects.filter(google_event_id=gid).first()

            if existing is None:
                profile = _auto_assign_profile(
                    title=data["title"],
                    recurring_event_id=data["recurring_event_id"],
                    profiles=profiles,
                    series_defaults=series_defaults,
                )
                Appointment.objects.create(
                    **data,
                    profile=profile,
                    missing_from_source=False,
                    last_seen_at=now,
                )
                if profile and profile.is_default_for_series and data["recurring_event_id"]:
                    series_defaults.setdefault(data["recurring_event_id"], profile)
                result.created += 1
                continue

            fields_changed = False
            for field in (
                "recurring_event_id",
                "title",
                "start_at",
                "end_at",
                "all_day",
                "location",
                "google_description",
                "source_status",
            ):
                if getattr(existing, field) != data[field]:
                    setattr(existing, field, data[field])
                    fields_changed = True

            if existing.missing_from_source:
                existing.missing_from_source = False
                fields_changed = True

            if existing.profile is None:
                auto_profile = _auto_assign_profile(
                    title=existing.title,
                    recurring_event_id=existing.recurring_event_id,
                    profiles=profiles,
                    series_defaults=series_defaults,
                )
                if auto_profile is not None:
                    existing.profile = auto_profile
                    fields_changed = True

            existing.last_seen_at = now
            if fields_changed:
                existing.save()
                result.updated += 1
            else:
                existing.save(update_fields=["last_seen_at"])
                result.unchanged += 1

            # Cancelled events that exist remotely require manual delete confirmation.
            if existing.source_status == Appointment.SOURCE_CANCELLED:
                for state in existing.sync_states.exclude(remote_id="").exclude(
                    status=SyncStatus.PENDING_DELETE
                ):
                    state.status = SyncStatus.PENDING_DELETE
                    state.save(update_fields=["status"])
                    result.marked_pending_delete += 1
            else:
                result.marked_out_of_sync += update_drift_states(existing)

        # Detect disappeared events inside the fetched window.
        local_tz = _local_tz()
        window_start_utc = datetime.combine(window_start, time.min, tzinfo=local_tz).astimezone(
            dt_timezone.utc
        )
        window_end_utc = datetime.combine(
            window_end, time(23, 59, 59), tzinfo=local_tz
        ).astimezone(dt_timezone.utc)

        missing_qs = Appointment.objects.filter(
            source=Appointment.SOURCE_GCAL,
            start_at__gte=window_start_utc,
            start_at__lte=window_end_utc,
        ).exclude(google_event_id__in=seen_ids)

        existing_synced_count = TargetSyncState.objects.filter(
            appointment__source=Appointment.SOURCE_GCAL,
            appointment__start_at__gte=window_start_utc,
            appointment__start_at__lte=window_end_utc,
        ).exclude(remote_id="").count()

        if len(parsed_events) == 0 and existing_synced_count > 0:
            result.warning = (
                "Calendar feed returned 0 events in the current window while synced "
                "appointments exist; skipped marking items as pending_delete for safety."
            )
            logger.warning(result.warning)
        else:
            for missing_appt in missing_qs:
                if not missing_appt.missing_from_source:
                    missing_appt.missing_from_source = True
                    missing_appt.save(update_fields=["missing_from_source", "updated_at"])
                for state in missing_appt.sync_states.exclude(remote_id="").exclude(
                    status=SyncStatus.PENDING_DELETE
                ):
                    state.status = SyncStatus.PENDING_DELETE
                    state.save(update_fields=["status"])
                    result.marked_pending_delete += 1

    return result


def refresh_from_gcal() -> GCalRefreshResult:
    ics_bytes = fetch_ics_bytes()
    return refresh_from_ics_bytes(ics_bytes)
