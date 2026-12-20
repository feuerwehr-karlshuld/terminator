"""Django admin registrations for inspection and user management."""
from django.contrib import admin

from .models import Appointment, EventProfile, TargetSession, TargetSyncState


@admin.register(EventProfile)
class EventProfileAdmin(admin.ModelAdmin):
    list_display = ("name", "match_mode", "match_pattern", "is_default_for_series", "updated_at")
    search_fields = ("name", "description", "match_pattern")


class TargetSyncStateInline(admin.TabularInline):
    model = TargetSyncState
    extra = 0
    readonly_fields = (
        "target",
        "remote_id",
        "status",
        "last_synced_hash",
        "last_synced_at",
        "last_checked_at",
        "last_error",
        "last_response_excerpt",
    )


@admin.register(Appointment)
class AppointmentAdmin(admin.ModelAdmin):
    list_display = ("title", "start_at", "all_day", "source", "profile", "source_status", "sync_enabled")
    list_filter = ("source", "source_status", "missing_from_source", "sync_enabled", "profile")
    search_fields = ("title", "location", "google_event_id")
    inlines = [TargetSyncStateInline]


@admin.register(TargetSession)
class TargetSessionAdmin(admin.ModelAdmin):
    # Never expose encrypted_auth_state blob in admin forms
    fields = (
        "target",
        "auth_status",
        "account_label",
        "token_expires_at",
        "refresh_expires_at",
        "last_verified_at",
        "last_error",
    )
    readonly_fields = fields
    list_display = ("target", "auth_status", "account_label", "token_expires_at", "last_verified_at")
