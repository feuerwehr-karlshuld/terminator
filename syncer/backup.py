"""Portable database JSON export/import (without media files) and missing-media recovery."""
from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any, Callable

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime, parse_time

from .images import clear_owner_image, download_image_for_owner
from .models import Appointment, EventProfile, TargetSyncState
from .services import propagate_profile_drift

MIN_EXPORT_SCHEMA_VERSION = 1
EXPORT_SCHEMA_VERSION = 1
# Keep this in sync with the latest migration in syncer/migrations/ (enforced by tests).
VERIFIED_DJANGO_MIGRATION = "0007_eventprofile_override_title"

# Sequential JSON backup upgraders: version N -> version N+1.
# When a future Django migration renames, splits, or transforms exported fields,
# bump EXPORT_SCHEMA_VERSION and add the corresponding pure-dict upgrader here.
MIGRATORS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {}


class BackupImportError(ValueError):
    """Raised when an imported JSON payload is invalid."""


@dataclass
class ImportResult:
    mode: str
    upgraded_from_version: int | None = None
    profiles_created: int = 0
    profiles_updated: int = 0
    appointments_imported: int = 0
    sync_states_imported: int = 0
    drift_marked: int = 0


@dataclass
class RedownloadResult:
    downloaded: int = 0
    failed: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


def _dt_iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _time_iso(t: time | None) -> str | None:
    return t.isoformat() if t else None


def _parse_dt(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    parsed = parse_datetime(raw)
    if parsed is not None and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.utc)
    return parsed


def _parse_t(raw: Any) -> time | None:
    if not raw or not isinstance(raw, str):
        return None
    return parse_time(raw)


def export_database_json() -> dict[str, Any]:
    """
    Export EventProfiles, Appointments, and TargetSyncStates as a portable JSON dict.
    Media binaries and encrypted TargetSessions are intentionally excluded.
    """
    profiles_data = []
    for p in EventProfile.objects.all().order_by("name"):
        profiles_data.append(
            {
                "name": p.name,
                "override_title": p.override_title,
                "subtitle": p.subtitle,
                "location": p.location,
                "text": p.text,
                "default_duration_minutes": p.default_duration_minutes,
                "match_mode": p.match_mode,
                "match_pattern": p.match_pattern,
                "is_default_for_series": p.is_default_for_series,
                "target_meta": p.target_meta or {},
                "heimat_info_target": p.heimat_info_target,
                "heimat_info_push": p.heimat_info_push,
                "image_url": p.image_url,
                "image_text": p.image_text,
                "django_cms_filer_id": p.django_cms_filer_id,
                "image_sha256": p.image_sha256,
                "image_source_url": p.image_source_url,
            }
        )

    appointments_data = []
    for a in Appointment.objects.select_related("profile").order_by("start_at", "google_event_id"):
        appointments_data.append(
            {
                "source": a.source,
                "google_event_id": a.google_event_id,
                "recurring_event_id": a.recurring_event_id,
                "profile_name": a.profile.name if a.profile else None,
                "title": a.title,
                "start_at": _dt_iso(a.start_at),
                "end_at": _dt_iso(a.end_at),
                "all_day": a.all_day,
                "location": a.location,
                "google_description": a.google_description,
                "override_title": a.override_title,
                "override_location": a.override_location,
                "override_subtitle": a.override_subtitle,
                "override_text": a.override_text,
                "override_start_time": _time_iso(a.override_start_time),
                "override_end_time": _time_iso(a.override_end_time),
                "override_image_url": a.override_image_url,
                "override_image_text": a.override_image_text,
                "override_django_cms_filer_id": a.override_django_cms_filer_id,
                "override_image_sha256": a.override_image_sha256,
                "override_image_source_url": a.override_image_source_url,
                "override_heimat_info_target": a.override_heimat_info_target,
                "override_heimat_info_push": a.override_heimat_info_push,
                "source_status": a.source_status,
                "missing_from_source": a.missing_from_source,
                "sync_enabled": a.sync_enabled,
                "last_seen_at": _dt_iso(a.last_seen_at),
            }
        )

    sync_states_data = []
    for s in TargetSyncState.objects.select_related("appointment").order_by(
        "appointment__google_event_id", "target"
    ):
        sync_states_data.append(
            {
                "google_event_id": s.appointment.google_event_id,
                "target": s.target,
                "remote_id": s.remote_id,
                "status": s.status,
                "last_synced_hash": s.last_synced_hash,
                "last_synced_at": _dt_iso(s.last_synced_at),
                "last_checked_at": _dt_iso(s.last_checked_at),
                "last_error": s.last_error,
                "last_response_excerpt": s.last_response_excerpt,
            }
        )

    return {
        "version": EXPORT_SCHEMA_VERSION,
        "django_migration": VERIFIED_DJANGO_MIGRATION,
        "exported_at": timezone.now().isoformat(),
        "profiles": profiles_data,
        "appointments": appointments_data,
        "sync_states": sync_states_data,
    }


def upgrade_backup_payload(
    data: Any,
    *,
    target_version: int | None = None,
    migrators: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
) -> tuple[dict[str, Any], int | None]:
    """
    Validate backup version and run any registered schema upgraders sequentially
    from the backup's version up to `target_version` (defaults to EXPORT_SCHEMA_VERSION).
    Returns (normalized_payload, original_version_if_upgraded).
    """
    if not isinstance(data, dict):
        raise BackupImportError("Backup file must be a JSON object.")
    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise BackupImportError(f"Invalid or missing backup schema version: {version!r}.")

    dest_version = EXPORT_SCHEMA_VERSION if target_version is None else target_version
    if version < MIN_EXPORT_SCHEMA_VERSION:
        raise BackupImportError(
            f"Unsupported backup version: {version!r} (minimum supported is {MIN_EXPORT_SCHEMA_VERSION})."
        )
    if version > dest_version:
        raise BackupImportError(
            f"This backup was created by a newer version of terminator (schema v{version}; "
            f"this instance supports up to v{dest_version}). Update terminator before importing."
        )

    registry = MIGRATORS if migrators is None else migrators
    if version == dest_version:
        return data, None

    payload = copy.deepcopy(data)
    original_version = version
    while version < dest_version:
        upgrader = registry.get(version)
        if upgrader is None:
            raise BackupImportError(
                f"No schema upgrader registered for backup version v{version} -> v{version + 1}."
            )
        payload = upgrader(payload)
        if not isinstance(payload, dict):
            raise BackupImportError(
                f"Schema upgrader v{version} -> v{version + 1} returned non-object payload."
            )
        version += 1
        payload["version"] = version
    return payload, original_version


def _validate_payload(data: Any) -> tuple[list[dict], list[dict], list[dict], int | None]:
    upgraded, upgraded_from = upgrade_backup_payload(data)
    profiles = upgraded.get("profiles")
    appointments = upgraded.get("appointments", [])
    sync_states = upgraded.get("sync_states", [])
    if not isinstance(profiles, list):
        raise BackupImportError("Backup JSON is missing a valid 'profiles' list.")
    if not isinstance(appointments, list) or not isinstance(sync_states, list):
        raise BackupImportError("Backup JSON has invalid 'appointments' or 'sync_states' list.")
    return profiles, appointments, sync_states, upgraded_from


def _profile_fields_from_dict(item: dict[str, Any]) -> dict[str, Any]:
    name = (item.get("name") or "").strip()
    if not name:
        raise BackupImportError("Found a profile entry without a name.")
    return {
        "name": name[:120],
        "override_title": (item.get("override_title") or "")[:255],
        "subtitle": (item.get("subtitle") or "")[:255],
        "location": (item.get("location") or "")[:255],
        "text": item.get("text") or "",
        "default_duration_minutes": item.get("default_duration_minutes"),
        "match_mode": item.get("match_mode") or "none",
        "match_pattern": (item.get("match_pattern") or "")[:200],
        "is_default_for_series": bool(item.get("is_default_for_series", True)),
        "target_meta": item.get("target_meta") if isinstance(item.get("target_meta"), dict) else {},
        "heimat_info_target": item.get("heimat_info_target") or "json_api",
        "heimat_info_push": bool(item.get("heimat_info_push", False)),
        "image_url": (item.get("image_url") or "")[:500],
        "image_text": (item.get("image_text") or "")[:255],
        "django_cms_filer_id": (item.get("django_cms_filer_id") or "")[:32],
        "image_sha256": (item.get("image_sha256") or "")[:64],
        "image_source_url": (item.get("image_source_url") or "")[:500],
    }


def import_database_json(data: Any, *, mode: str) -> ImportResult:
    """
    Import a JSON backup exported by `export_database_json`.
    - mode == "replace_all": drops existing sync states, appointments, and profiles and restores all from backup.
    - mode == "profiles_only": updates matching profiles by name, adds new ones, leaves local-only profiles intact.
    """
    if mode not in ("replace_all", "profiles_only"):
        raise BackupImportError(f"Invalid import mode: {mode!r}")

    profiles_raw, appointments_raw, sync_states_raw, upgraded_from = _validate_payload(data)
    result = ImportResult(mode=mode, upgraded_from_version=upgraded_from)

    with transaction.atomic():
        if mode == "profiles_only":
            for item in profiles_raw:
                fields = _profile_fields_from_dict(item)
                name = fields.pop("name")
                existing = EventProfile.objects.filter(name=name).first()
                if existing is not None:
                    image_ref_changed = (
                        existing.image_url != fields["image_url"]
                        or existing.django_cms_filer_id != fields["django_cms_filer_id"]
                    )
                    for k, v in fields.items():
                        setattr(existing, k, v)
                    if image_ref_changed:
                        clear_owner_image(existing, is_override=False)
                        existing.image_sha256 = fields["image_sha256"]
                        existing.image_source_url = fields["image_source_url"]
                    existing.save()
                    result.profiles_updated += 1
                    result.drift_marked += propagate_profile_drift(existing)
                else:
                    EventProfile.objects.create(name=name, **fields)
                    result.profiles_created += 1
            return result

        # mode == "replace_all"
        TargetSyncState.objects.all().delete()
        Appointment.objects.all().delete()
        EventProfile.objects.all().delete()

        profiles_by_name: dict[str, EventProfile] = {}
        for item in profiles_raw:
            fields = _profile_fields_from_dict(item)
            prof = EventProfile.objects.create(**fields)
            profiles_by_name[prof.name] = prof
            result.profiles_created += 1

        appointments_by_gid: dict[str, Appointment] = {}
        for item in appointments_raw:
            gid = (item.get("google_event_id") or "").strip()
            if not gid:
                raise BackupImportError("Found an appointment entry without google_event_id.")
            start_at = _parse_dt(item.get("start_at"))
            if start_at is None:
                raise BackupImportError(f"Appointment '{gid}' is missing a valid start_at.")
            prof_name = item.get("profile_name")
            profile = profiles_by_name.get(prof_name) if prof_name else None
            raw_source = item.get("source")
            source = (
                raw_source
                if raw_source in (Appointment.SOURCE_GCAL, Appointment.SOURCE_MANUAL)
                else Appointment.SOURCE_GCAL
            )
            appt = Appointment.objects.create(
                source=source,
                google_event_id=gid[:255],
                recurring_event_id=(item.get("recurring_event_id") or "")[:255],
                profile=profile,
                title=(item.get("title") or "")[:255],
                start_at=start_at,
                end_at=_parse_dt(item.get("end_at")),
                all_day=bool(item.get("all_day", False)),
                location=(item.get("location") or "")[:255],
                google_description=item.get("google_description") or "",
                override_title=(item.get("override_title") or "")[:255],
                override_location=(item.get("override_location") or "")[:255],
                override_subtitle=(item.get("override_subtitle") or "")[:255],
                override_text=item.get("override_text") or "",
                override_start_time=_parse_t(item.get("override_start_time")),
                override_end_time=_parse_t(item.get("override_end_time")),
                override_image_url=(item.get("override_image_url") or "")[:500],
                override_image_text=(item.get("override_image_text") or "")[:255],
                override_django_cms_filer_id=(item.get("override_django_cms_filer_id") or "")[:32],
                override_image_sha256=(item.get("override_image_sha256") or "")[:64],
                override_image_source_url=(item.get("override_image_source_url") or "")[:500],
                override_heimat_info_target=(item.get("override_heimat_info_target") or "")[:32],
                override_heimat_info_push=item.get("override_heimat_info_push"),
                source_status=item.get("source_status") or Appointment.SOURCE_CONFIRMED,
                missing_from_source=bool(item.get("missing_from_source", False)),
                sync_enabled=bool(item.get("sync_enabled", True)),
                last_seen_at=_parse_dt(item.get("last_seen_at")),
            )
            appointments_by_gid[appt.google_event_id] = appt
            result.appointments_imported += 1

        for item in sync_states_raw:
            gid = (item.get("google_event_id") or "").strip()
            appt = appointments_by_gid.get(gid)
            if appt is None:
                continue
            TargetSyncState.objects.create(
                appointment=appt,
                target=item.get("target") or "",
                remote_id=(item.get("remote_id") or "")[:128],
                status=item.get("status") or "pending",
                last_synced_hash=(item.get("last_synced_hash") or "")[:64],
                last_synced_at=_parse_dt(item.get("last_synced_at")),
                last_checked_at=_parse_dt(item.get("last_checked_at")),
                last_error=item.get("last_error") or "",
                last_response_excerpt=item.get("last_response_excerpt") or "",
            )
            result.sync_states_imported += 1

    return result


def redownload_missing_images(*, transport=None) -> RedownloadResult:
    """Re-download locally missing cached images for EventProfiles and Appointment overrides."""
    res = RedownloadResult()

    for prof in EventProfile.objects.all():
        if not (prof.image_url or prof.django_cms_filer_id):
            continue
        if prof.has_cached_image:
            res.skipped += 1
            continue
        ok, msg = download_image_for_owner(prof, is_override=False, transport=transport)
        if ok:
            res.downloaded += 1
        else:
            res.failed += 1
            res.errors.append(f"Profile '{prof.name}': {msg}")

    for appt in Appointment.objects.all():
        if not (appt.override_image_url or appt.override_django_cms_filer_id):
            continue
        has_file = bool(appt.override_image_file and os.path.isfile(appt.override_image_file.path))
        if has_file:
            res.skipped += 1
            continue
        ok, msg = download_image_for_owner(appt, is_override=True, transport=transport)
        if ok:
            res.downloaded += 1
        else:
            res.failed += 1
            res.errors.append(f"Appointment '{appt.title}': {msg}")

    return res
