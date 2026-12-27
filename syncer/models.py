"""Database models for terminator."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone

from django.conf import settings
from django.db import models
from django.utils import timezone


class TargetChoice(models.TextChoices):
    DJANGO_CMS = "django_cms", "Feuerwehr Karlshuld (Django CMS)"
    JSON_API = "json_api", "heimat-info.de (Feuerwehr Karlshuld)"
    JSON_API_JUGEND = "json_api_jugend", "heimat-info.de (Jugendfeuerwehr)"


HEIMAT_INFO_TARGET_CHOICES: list[tuple[str, str]] = [
    (TargetChoice.JSON_API, "Feuerwehr Karlshuld"),
    (TargetChoice.JSON_API_JUGEND, "Jugendfeuerwehr"),
]


class AuthStatus(models.TextChoices):
    NOT_SIGNED_IN = "not_signed_in", "Not signed in"
    CONNECTED = "connected", "Connected"
    EXPIRED = "expired", "Expired"
    ERROR = "error", "Error"


class SyncStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    OUT_OF_SYNC = "out_of_sync", "Out of sync"
    SYNCED = "synced", "Synced"
    ERROR = "error", "Error"
    PENDING_DELETE = "pending_delete", "Pending delete"


class MatchMode(models.TextChoices):
    NONE = "none", "Manual only"
    EXACT = "exact", "Exact title match"
    PREFIX = "prefix", "Title starts with"
    CONTAINS = "contains", "Title contains"


# Known taxonomy choices observed in har/www.feuerwehr-karlshuld.de/
DJANGO_CMS_TAG_CHOICES: list[tuple[str, str]] = [
    ("4", "Feuerwehr"),
    ("5", "Jugend"),
    ("3", "Verein"),
]

DJANGO_CMS_POOL_CHOICES: list[tuple[str, str]] = [
    ("4", "Termine / Atemschutzübung"),
    ("3", "Termine / Gerätepflege"),
    ("5", "Termine / Jugend"),
    ("2", "Termine / Monatsübung"),
]


class EventProfile(models.Model):
    """Reusable metadata profile shared across recurring and related single events."""

    name = models.CharField(max_length=120, unique=True)
    override_title = models.CharField(
        max_length=255,
        blank=True,
        help_text="Optional title override (leave blank to use the Google Calendar title).",
    )
    subtitle = models.CharField(max_length=255, blank=True)
    location = models.CharField(
        max_length=255,
        blank=True,
        help_text="Default short address / venue name (maps to bezeichnung_adresse / location).",
    )
    text = models.TextField(blank=True)
    default_duration_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Default duration for appointments (used if Google Calendar has no end time).",
    )
    match_mode = models.CharField(
        max_length=16, choices=MatchMode.choices, default=MatchMode.NONE
    )
    match_pattern = models.CharField(max_length=200, blank=True)
    is_default_for_series = models.BooleanField(
        default=True,
        help_text="Reuse this profile for future instances sharing the same recurring_event_id.",
    )
    target_meta = models.JSONField(
        default=dict,
        blank=True,
        help_text="Optional target-specific settings (e.g. django_cms tags/pool IDs).",
    )
    heimat_info_target = models.CharField(
        max_length=32,
        choices=HEIMAT_INFO_TARGET_CHOICES,
        default=TargetChoice.JSON_API,
        verbose_name="heimat-info.de account",
        help_text="Which heimat-info.de account to sync appointments with this profile to.",
    )
    heimat_info_push = models.BooleanField(
        default=False,
        verbose_name="heimat-info.de push notification",
        help_text="Send mobile push notification as appointment reminder on heimat-info.de (default: off).",
    )
    image_url = models.URLField(
        max_length=500,
        blank=True,
        help_text="Link to image on feuerwehr-karlshuld.de (recommended: /admin/filer/image/<id>/change/).",
    )
    image_text = models.CharField(
        max_length=255,
        blank=True,
        help_text="Optional image caption / alt text (image_text on feuerwehr-karlshuld.de).",
    )
    django_cms_filer_id = models.CharField(
        max_length=32,
        blank=True,
        help_text="Filer image ID on feuerwehr-karlshuld.de (auto-extracted from admin URL).",
    )
    image_file = models.FileField(upload_to="images/", blank=True)
    image_sha256 = models.CharField(max_length=64, blank=True)
    image_source_url = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    @property
    def django_cms_tags(self) -> list[str]:
        raw = (self.target_meta or {}).get("django_cms_tags", [])
        return [str(v) for v in raw]

    @property
    def django_cms_pool(self) -> list[str]:
        raw = (self.target_meta or {}).get("django_cms_pool", [])
        return [str(v) for v in raw]

    @property
    def has_cached_image(self) -> bool:
        if not self.image_file:
            return False
        try:
            return os.path.isfile(self.image_file.path)
        except (ValueError, OSError):
            return False

    def matches_title(self, title: str) -> bool:
        pattern = (self.match_pattern or "").strip().casefold()
        if not pattern or self.match_mode == MatchMode.NONE:
            return False
        candidate = (title or "").strip().casefold()
        if self.match_mode == MatchMode.EXACT:
            return candidate == pattern
        if self.match_mode == MatchMode.PREFIX:
            return candidate.startswith(pattern)
        if self.match_mode == MatchMode.CONTAINS:
            return pattern in candidate
        return False


class Appointment(models.Model):
    """Single appointment occurrence imported from Google Calendar."""

    SOURCE_GCAL = "gcal"
    SOURCE_MANUAL = "manual"
    SOURCE_CHOICES = [
        (SOURCE_GCAL, "Google Calendar"),
        (SOURCE_MANUAL, "Manual"),
    ]

    SOURCE_CONFIRMED = "confirmed"
    SOURCE_CANCELLED = "cancelled"
    SOURCE_STATUS_CHOICES = [
        (SOURCE_CONFIRMED, "Confirmed"),
        (SOURCE_CANCELLED, "Cancelled"),
    ]

    source = models.CharField(
        max_length=16, choices=SOURCE_CHOICES, default=SOURCE_GCAL, db_index=True
    )
    google_event_id = models.CharField(max_length=255, unique=True)
    recurring_event_id = models.CharField(max_length=255, blank=True, db_index=True)
    profile = models.ForeignKey(
        EventProfile,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="appointments",
    )
    title = models.CharField(max_length=255)
    start_at = models.DateTimeField(db_index=True)
    end_at = models.DateTimeField(null=True, blank=True)
    all_day = models.BooleanField(default=False)
    location = models.CharField(max_length=255, blank=True)
    google_description = models.TextField(blank=True)
    
    override_title = models.CharField(
        max_length=255, blank=True, help_text="Overrides the Google Calendar title."
    )
    override_location = models.CharField(
        max_length=255,
        blank=True,
        help_text="Overrides the profile or Google Calendar location (short address).",
    )
    override_subtitle = models.CharField(
        max_length=255, blank=True, help_text="Overrides the profile subtitle."
    )
    override_text = models.TextField(
        blank=True,
        help_text="Overrides the profile or Google Calendar text.",
    )
    override_start_time = models.TimeField(
        null=True,
        blank=True,
        help_text="Overrides the start time (date stays fixed from Google Calendar).",
    )
    override_end_time = models.TimeField(
        null=True,
        blank=True,
        help_text="Overrides the end time (date stays fixed from Google Calendar).",
    )
    override_image_url = models.URLField(
        max_length=500,
        blank=True,
        help_text="Overrides the profile image URL for this appointment.",
    )
    override_image_text = models.CharField(
        max_length=255,
        blank=True,
        help_text="Overrides the profile image caption / alt text.",
    )
    override_django_cms_filer_id = models.CharField(
        max_length=32,
        blank=True,
        help_text="Overrides the profile Filer image ID on feuerwehr-karlshuld.de.",
    )
    override_image_file = models.FileField(upload_to="images/", blank=True)
    override_image_sha256 = models.CharField(max_length=64, blank=True)
    override_image_source_url = models.CharField(max_length=500, blank=True)
    override_heimat_info_target = models.CharField(
        max_length=32,
        choices=HEIMAT_INFO_TARGET_CHOICES,
        blank=True,
        default="",
        verbose_name="heimat-info.de account",
        help_text="Leave blank to use profile setting (default: Feuerwehr Karlshuld).",
    )
    override_heimat_info_push = models.BooleanField(
        null=True,
        blank=True,
        default=None,
        verbose_name="heimat-info.de push notification",
        help_text="Leave unset to use profile setting (default: off).",
    )

    source_status = models.CharField(
        max_length=20, choices=SOURCE_STATUS_CHOICES, default=SOURCE_CONFIRMED
    )
    missing_from_source = models.BooleanField(default=False)
    sync_enabled = models.BooleanField(default=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start_at", "title"]

    def __str__(self) -> str:
        return f"{self.title} ({timezone.localtime(self.start_at):%Y-%m-%d %H:%M})"

    @staticmethod
    def generate_manual_event_id() -> str:
        return f"manual-{uuid.uuid4().hex}"

    @property
    def is_manual(self) -> bool:
        return self.source == self.SOURCE_MANUAL

    @property
    def resolved_title(self) -> str:
        if self.override_title.strip():
            return self.override_title.strip()
        if self.profile and self.profile.override_title.strip():
            return self.profile.override_title.strip()
        return self.title.strip()

    @property
    def resolved_all_day(self) -> bool:
        return (
            self.all_day
            and self.override_start_time is None
            and self.override_end_time is None
        )

    @property
    def resolved_start_at(self) -> datetime:
        if self.override_start_time is not None:
            local_tz = timezone.get_current_timezone()
            local_date = timezone.localtime(self.start_at, local_tz).date()
            combined = datetime.combine(local_date, self.override_start_time)
            return timezone.make_aware(combined, local_tz).astimezone(dt_timezone.utc)
        return self.start_at

    @property
    def resolved_end_at(self) -> datetime | None:
        if self.override_end_time is not None:
            local_tz = timezone.get_current_timezone()
            base_dt = self.end_at or self.resolved_start_at
            local_date = timezone.localtime(base_dt, local_tz).date()
            combined = datetime.combine(local_date, self.override_end_time)
            return timezone.make_aware(combined, local_tz).astimezone(dt_timezone.utc)
        end = self.end_at
        if not end and not self.resolved_all_day and self.profile and self.profile.default_duration_minutes:
            end = self.resolved_start_at + timedelta(minutes=self.profile.default_duration_minutes)
        return end

    @property
    def resolved_location(self) -> str:
        if self.override_location.strip():
            return self.override_location.strip()
        if self.profile and self.profile.location.strip():
            return self.profile.location.strip()
        return self.location.strip()

    @property
    def resolved_subtitle(self) -> str:
        if self.override_subtitle.strip():
            return self.override_subtitle.strip()
        if self.profile and self.profile.subtitle.strip():
            return self.profile.subtitle.strip()
        return ""

    @property
    def resolved_text(self) -> str:
        if self.override_text.strip():
            return self.override_text.strip()
        if self.profile and self.profile.text.strip():
            return self.profile.text.strip()
        return self.google_description.strip()

    @property
    def has_override_image(self) -> bool:
        return bool(
            self.override_image_url.strip()
            or self.override_django_cms_filer_id.strip()
            or self.override_image_file
        )

    @property
    def resolved_image_url(self) -> str:
        if self.has_override_image:
            return self.override_image_url.strip()
        if self.profile:
            return self.profile.image_url.strip()
        return ""

    @property
    def resolved_django_cms_filer_id(self) -> str:
        if self.has_override_image:
            return self.override_django_cms_filer_id.strip()
        if self.profile:
            return self.profile.django_cms_filer_id.strip()
        return ""

    @property
    def resolved_image_text(self) -> str:
        if self.override_image_text.strip():
            return self.override_image_text.strip()
        if self.profile and self.profile.image_text.strip():
            return self.profile.image_text.strip()
        return ""

    @property
    def resolved_image_file(self):
        if self.has_override_image:
            return self.override_image_file or None
        if self.profile:
            return self.profile.image_file or None
        return None

    @property
    def resolved_image_sha256(self) -> str:
        if self.has_override_image:
            return self.override_image_sha256.strip()
        if self.profile:
            return self.profile.image_sha256.strip()
        return ""

    @property
    def has_cached_image(self) -> bool:
        f = self.resolved_image_file
        if not f:
            return False
        try:
            return os.path.isfile(f.path)
        except (ValueError, OSError):
            return False

    @property
    def resolved_heimat_info_target(self) -> str:
        if self.override_heimat_info_target in (
            TargetChoice.JSON_API,
            TargetChoice.JSON_API_JUGEND,
        ):
            return self.override_heimat_info_target
        if self.profile and self.profile.heimat_info_target in (
            TargetChoice.JSON_API,
            TargetChoice.JSON_API_JUGEND,
        ):
            return self.profile.heimat_info_target
        return TargetChoice.JSON_API

    @property
    def resolved_heimat_info_target_label(self) -> str:
        if self.resolved_heimat_info_target == TargetChoice.JSON_API_JUGEND:
            return "Jugendfeuerwehr"
        return "Feuerwehr Karlshuld"

    @property
    def resolved_heimat_info_push(self) -> bool:
        if self.override_heimat_info_push is not None:
            return bool(self.override_heimat_info_push)
        if self.profile is not None:
            return bool(self.profile.heimat_info_push)
        return False

    def active_targets(self, enabled: list[str] | None = None) -> list[str]:
        """Return enabled targets this appointment should sync to (CMS + selected heimat-info account)."""
        if enabled is None:
            enabled = []
            if settings.TARGET_DJANGO_CMS_ENABLED:
                enabled.append(TargetChoice.DJANGO_CMS)
            if settings.TARGET_JSON_API_ENABLED:
                enabled.extend([TargetChoice.JSON_API, TargetChoice.JSON_API_JUGEND])
        selected_heimat = self.resolved_heimat_info_target
        return [
            t
            for t in enabled
            if t == TargetChoice.DJANGO_CMS or t == selected_heimat
        ]

    def is_in_sync_window(self, now=None) -> bool:
        now = now or timezone.now()
        today_local = timezone.localtime(now).date()
        window_start = today_local - timedelta(days=settings.SYNC_PAST_DAYS)
        window_end = today_local + timedelta(days=settings.SYNC_FUTURE_DAYS)
        event_date = timezone.localtime(self.start_at).date()
        return window_start <= event_date <= window_end

    def is_eligible_for_sync(self, now=None) -> bool:
        return (
            self.sync_enabled
            and not self.missing_from_source
            and self.source_status == self.SOURCE_CONFIRMED
            and self.is_in_sync_window(now=now)
        )


class TargetSyncState(models.Model):
    """Per-target sync status and remote ID for appointments created by terminator."""

    appointment = models.ForeignKey(
        Appointment, on_delete=models.CASCADE, related_name="sync_states"
    )
    target = models.CharField(max_length=32, choices=TargetChoice.choices)
    remote_id = models.CharField(max_length=128, blank=True)
    status = models.CharField(
        max_length=32, choices=SyncStatus.choices, default=SyncStatus.PENDING
    )
    last_synced_hash = models.CharField(max_length=64, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    last_response_excerpt = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["appointment", "target"],
                name="uniq_appointment_target_sync_state",
            )
        ]
        ordering = ["target"]

    def __str__(self) -> str:
        return f"{self.appointment_id}:{self.target}={self.status}"

    @property
    def remote_url(self) -> str:
        if not self.remote_id:
            return ""
        if self.target == TargetChoice.DJANGO_CMS:
            base = settings.TARGET_DJANGO_CMS_BASE_URL.rstrip("/")
            return f"{base}/admin/calendar/termin/{self.remote_id}/change/"
        return ""


class TargetSession(models.Model):
    """Encrypted pass-through auth state for a target website (never stores passwords)."""

    target = models.CharField(
        max_length=32, primary_key=True, choices=TargetChoice.choices
    )
    encrypted_auth_state = models.BinaryField(default=b"", blank=True)
    auth_status = models.CharField(
        max_length=32, choices=AuthStatus.choices, default=AuthStatus.NOT_SIGNED_IN
    )
    account_label = models.CharField(max_length=160, blank=True)
    token_expires_at = models.DateTimeField(null=True, blank=True)
    refresh_expires_at = models.DateTimeField(null=True, blank=True)
    last_verified_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"{self.target} ({self.auth_status})"

    @property
    def is_token_expired_locally(self) -> bool:
        return bool(
            self.token_expires_at and timezone.now() >= self.token_expires_at
        )

    @property
    def effective_auth_status(self) -> str:
        if self.auth_status == AuthStatus.CONNECTED and self.is_token_expired_locally:
            return AuthStatus.EXPIRED
        return self.auth_status

    @property
    def effective_auth_status_display(self) -> str:
        if self.auth_status == AuthStatus.CONNECTED and self.is_token_expired_locally:
            return "Token expired"
        return self.get_auth_status_display()

    @property
    def token_expiry_hint(self) -> str:
        if self.auth_status != AuthStatus.CONNECTED or not self.token_expires_at:
            return ""
        delta_seconds = int((self.token_expires_at - timezone.now()).total_seconds())
        if delta_seconds <= 0:
            return "Access token expired"
        minutes = max(1, delta_seconds // 60)
        if minutes >= 60:
            hours = minutes // 60
            rem = minutes % 60
            return f"Expires in {hours}h {rem}m" if rem else f"Expires in {hours}h"
        return f"Expires in {minutes}m"
