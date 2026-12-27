"""High-level orchestration services for authentication, explicit syncing, and drift updates."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

from django.conf import settings
from django.utils import timezone

from .adapters import DjangoCmsAdapter, JsonApiAdapter, TargetAdapter
from .crypto import CryptoConfigError, decrypt_auth_state, encrypt_auth_state
from .gcal import update_drift_states
from .hashing import build_payload
from .images import download_image_for_owner
from .models import (
    Appointment,
    AuthStatus,
    EventProfile,
    SyncStatus,
    TargetChoice,
    TargetSession,
    TargetSyncState,
)


def enabled_targets() -> list[str]:
    targets: list[str] = []
    if settings.TARGET_DJANGO_CMS_ENABLED:
        targets.append(TargetChoice.DJANGO_CMS)
    if settings.TARGET_JSON_API_ENABLED:
        targets.append(TargetChoice.JSON_API)
        targets.append(TargetChoice.JSON_API_JUGEND)
    return targets


def is_json_api_target(target: str) -> bool:
    return target in (TargetChoice.JSON_API, TargetChoice.JSON_API_JUGEND)


def get_adapter(target: str) -> TargetAdapter:
    if target == TargetChoice.DJANGO_CMS:
        return DjangoCmsAdapter()
    if target == TargetChoice.JSON_API:
        return JsonApiAdapter(target=TargetChoice.JSON_API)
    if target == TargetChoice.JSON_API_JUGEND:
        return JsonApiAdapter(target=TargetChoice.JSON_API_JUGEND)
    raise ValueError(f"Unknown target: {target}")


def get_or_create_session(target: str) -> TargetSession:
    session, _ = TargetSession.objects.get_or_create(target=target)
    return session


def sign_in_target(target: str, username: str, password: str) -> tuple[bool, str]:
    """Authenticate using in-memory credentials (Option A) and store only encrypted auth state."""
    adapter = get_adapter(target)
    result = adapter.login(username, password)
    session = get_or_create_session(target)
    now = timezone.now()

    if not result.ok:
        session.auth_status = AuthStatus.ERROR
        session.last_error = result.error
        session.last_verified_at = now
        session.save(
            update_fields=["auth_status", "last_error", "last_verified_at", "updated_at"]
        )
        return False, result.error

    try:
        encrypted = encrypt_auth_state(result.auth_state)
    except CryptoConfigError as exc:
        session.auth_status = AuthStatus.ERROR
        session.last_error = str(exc)
        session.save(update_fields=["auth_status", "last_error", "updated_at"])
        return False, str(exc)

    session.encrypted_auth_state = encrypted
    session.auth_status = AuthStatus.CONNECTED
    session.account_label = result.account_label
    session.token_expires_at = result.token_expires_at
    session.refresh_expires_at = result.refresh_expires_at
    session.last_verified_at = now
    session.last_error = ""
    session.save()
    return True, "Signed in and verified."


def check_target_session(target: str) -> TargetSession:
    session = get_or_create_session(target)
    now = timezone.now()
    if not session.encrypted_auth_state:
        session.auth_status = AuthStatus.NOT_SIGNED_IN
        session.last_error = ""
        session.last_verified_at = now
        session.save(
            update_fields=["auth_status", "last_error", "last_verified_at", "updated_at"]
        )
        return session

    try:
        auth_state = decrypt_auth_state(session.encrypted_auth_state)
    except CryptoConfigError as exc:
        session.auth_status = AuthStatus.ERROR
        session.last_error = str(exc)
        session.last_verified_at = now
        session.save(
            update_fields=["auth_status", "last_error", "last_verified_at", "updated_at"]
        )
        return session

    result = get_adapter(target).check_auth(auth_state)
    if result.status == AuthStatus.EXPIRED:
        refreshed = _try_refresh_auth_state(target, session, auth_state)
        if refreshed is not None:
            auth_state = refreshed
            result = get_adapter(target).check_auth(auth_state)
    session.auth_status = result.status
    session.last_error = result.error
    session.token_expires_at = result.token_expires_at or session.token_expires_at
    session.refresh_expires_at = result.refresh_expires_at or session.refresh_expires_at
    session.last_verified_at = now
    session.save(
        update_fields=[
            "auth_status",
            "last_error",
            "token_expires_at",
            "refresh_expires_at",
            "last_verified_at",
            "updated_at",
        ]
    )
    return session


def refresh_target_session(target: str) -> TargetSession:
    """Refresh the stored token for a heimat-info target if signed in."""
    session = get_or_create_session(target)
    if not is_json_api_target(target) or not session.encrypted_auth_state:
        return session

    now = timezone.now()
    try:
        auth_state = decrypt_auth_state(session.encrypted_auth_state)
    except CryptoConfigError as exc:
        session.auth_status = AuthStatus.ERROR
        session.last_error = str(exc)
        session.last_verified_at = now
        session.save(
            update_fields=["auth_status", "last_error", "last_verified_at", "updated_at"]
        )
        return session

    adapter = get_adapter(target)
    refresh_fn = getattr(adapter, "refresh_auth", None)
    if refresh_fn is None:
        return session

    refreshed = refresh_fn(auth_state)
    if refreshed is None:
        return session

    if refreshed.ok:
        try:
            encrypted = encrypt_auth_state(refreshed.auth_state)
        except CryptoConfigError as exc:
            session.auth_status = AuthStatus.ERROR
            session.last_error = str(exc)
            session.last_verified_at = now
            session.save(
                update_fields=["auth_status", "last_error", "last_verified_at", "updated_at"]
            )
            return session

        session.encrypted_auth_state = encrypted
        session.auth_status = AuthStatus.CONNECTED
        session.token_expires_at = refreshed.token_expires_at or session.token_expires_at
        session.refresh_expires_at = refreshed.refresh_expires_at or session.refresh_expires_at
        session.last_verified_at = now
        session.last_error = ""
        session.save(
            update_fields=[
                "encrypted_auth_state",
                "auth_status",
                "token_expires_at",
                "refresh_expires_at",
                "last_verified_at",
                "last_error",
                "updated_at",
            ]
        )
        return session

    err_lower = (refreshed.error or "").lower()
    if "expired" in err_lower or "401/403" in err_lower or "no refresh token" in err_lower:
        session.auth_status = AuthStatus.EXPIRED
    else:
        session.auth_status = AuthStatus.ERROR
    session.last_error = refreshed.error
    session.last_verified_at = now
    session.save(
        update_fields=["auth_status", "last_error", "last_verified_at", "updated_at"]
    )
    return session


def sign_out_target(target: str) -> None:
    session = get_or_create_session(target)
    session.encrypted_auth_state = b""
    session.auth_status = AuthStatus.NOT_SIGNED_IN
    session.account_label = ""
    session.token_expires_at = None
    session.refresh_expires_at = None
    session.last_error = ""
    session.last_verified_at = timezone.now()
    session.save()


def propagate_profile_drift(profile: EventProfile) -> int:
    """Mark all synced appointments linked to a profile as out_of_sync if payload changed."""
    changed = 0
    for appt in profile.appointments.all():
        changed += update_drift_states(appt)
    return changed


def _mark_session_expired(target: str, message: str) -> None:
    session = get_or_create_session(target)
    session.auth_status = AuthStatus.EXPIRED
    session.last_error = message
    session.last_verified_at = timezone.now()
    session.save(update_fields=["auth_status", "last_error", "last_verified_at", "updated_at"])


def _try_refresh_auth_state(
    target: str, session: TargetSession, auth_state: dict
) -> dict | None:
    """Attempt adapter.refresh_auth() and persist updated encrypted auth state on success."""
    adapter = get_adapter(target)
    refresh_fn = getattr(adapter, "refresh_auth", None)
    if refresh_fn is None:
        return None
    refreshed = refresh_fn(auth_state)
    if refreshed is None or not refreshed.ok:
        return None
    try:
        encrypted = encrypt_auth_state(refreshed.auth_state)
    except CryptoConfigError:
        return None
    now = timezone.now()
    session.encrypted_auth_state = encrypted
    session.auth_status = AuthStatus.CONNECTED
    session.token_expires_at = refreshed.token_expires_at or session.token_expires_at
    session.refresh_expires_at = refreshed.refresh_expires_at or session.refresh_expires_at
    session.last_verified_at = now
    session.last_error = ""
    session.save(
        update_fields=[
            "encrypted_auth_state",
            "auth_status",
            "token_expires_at",
            "refresh_expires_at",
            "last_verified_at",
            "last_error",
            "updated_at",
        ]
    )
    return refreshed.auth_state


def _load_auth_state_checked(target: str) -> tuple[dict | None, str]:
    session = get_or_create_session(target)
    if not session.encrypted_auth_state:
        return None, "Not signed in. Open Connections to authenticate."
    try:
        auth_state = decrypt_auth_state(session.encrypted_auth_state)
    except CryptoConfigError as exc:
        return None, str(exc)
    if session.is_token_expired_locally:
        refreshed = _try_refresh_auth_state(target, session, auth_state)
        if refreshed is not None:
            return refreshed, ""
    return auth_state, ""


def sync_appointment_to_target(
    appointment: Appointment,
    target: str,
    *,
    auth_state: dict | None = None,
) -> tuple[bool, str, bool]:
    """
    Explicitly push one appointment to one target.
    Returns (ok, message, auth_expired).
    """
    if not appointment.sync_enabled:
        return False, "Sync is disabled (don't sync) for this appointment.", False

    state, _ = TargetSyncState.objects.get_or_create(appointment=appointment, target=target)
    if state.status == SyncStatus.PENDING_DELETE:
        return False, "Appointment is pending delete confirmation; sync skipped.", False

    if auth_state is None:
        auth_state, err = _load_auth_state_checked(target)
        if auth_state is None:
            state.status = SyncStatus.ERROR
            state.last_error = err
            state.last_checked_at = timezone.now()
            state.save(update_fields=["status", "last_error", "last_checked_at"])
            return False, err, True

    if (
        is_json_api_target(target)
        and (appointment.resolved_image_url or appointment.resolved_django_cms_filer_id)
        and not appointment.has_cached_image
    ):
        is_override = appointment.has_override_image
        owner = appointment if is_override else appointment.profile
        if owner is not None:
            ok_dl, dl_msg = download_image_for_owner(owner, is_override=is_override)
            if not ok_dl:
                state.status = SyncStatus.ERROR
                state.last_error = f"Image download failed before upload: {dl_msg}"
                state.last_checked_at = timezone.now()
                state.save(update_fields=["status", "last_error", "last_checked_at"])
                return False, state.last_error, False

    adapter = get_adapter(target)
    payload = build_payload(appointment, target)
    payload_hash = payload.payload_hash()
    now = timezone.now()

    if state.remote_id:
        res = adapter.update(auth_state, state.remote_id, payload)
    else:
        res = adapter.create(auth_state, payload)

    if res.auth_expired:
        session = get_or_create_session(target)
        refreshed = _try_refresh_auth_state(target, session, auth_state)
        if refreshed is not None:
            auth_state = refreshed
            res = (
                adapter.update(auth_state, state.remote_id, payload)
                if state.remote_id
                else adapter.create(auth_state, payload)
            )

    state.last_checked_at = now
    if res.auth_expired:
        _mark_session_expired(target, res.error or "Session expired.")
        if res.remote_id:
            state.remote_id = res.remote_id
        state.status = SyncStatus.ERROR
        state.last_error = res.error or "Session expired."
        state.last_response_excerpt = res.response_excerpt
        state.save()
        return False, state.last_error, True

    if not res.ok:
        if res.remote_id:
            state.remote_id = res.remote_id
        state.status = SyncStatus.ERROR
        state.last_error = res.error
        state.last_response_excerpt = res.response_excerpt
        state.save()
        return False, res.error, False

    state.remote_id = res.remote_id
    state.status = SyncStatus.SYNCED
    state.last_synced_hash = payload_hash
    state.last_synced_at = now
    state.last_error = ""
    state.last_response_excerpt = ""
    state.save()
    return True, f"Synced to {target} (remote ID: {res.remote_id}).", False


def delete_appointment_from_target(
    appointment: Appointment,
    target: str,
    *,
    auth_state: dict | None = None,
) -> tuple[bool, str, bool]:
    """Explicitly delete a terminator-created appointment from one target."""
    state = TargetSyncState.objects.filter(appointment=appointment, target=target).first()
    if not state or not state.remote_id:
        return True, "No remote appointment tracked for this target.", False

    if auth_state is None:
        auth_state, err = _load_auth_state_checked(target)
        if auth_state is None:
            return False, err, True

    res = get_adapter(target).delete(auth_state, state.remote_id)
    if res.auth_expired:
        session = get_or_create_session(target)
        refreshed = _try_refresh_auth_state(target, session, auth_state)
        if refreshed is not None:
            res = get_adapter(target).delete(refreshed, state.remote_id)
    state.last_checked_at = timezone.now()

    if res.auth_expired:
        _mark_session_expired(target, res.error or "Session expired.")
        state.last_error = res.error
        state.save(update_fields=["last_checked_at", "last_error"])
        return False, state.last_error, True

    if not res.ok:
        if res.remote_id:
            state.remote_id = res.remote_id
        state.status = SyncStatus.ERROR
        state.last_error = res.error
        state.last_response_excerpt = res.response_excerpt
        state.save()
        return False, res.error, False

    state.remote_id = ""
    state.last_synced_hash = ""
    state.last_error = ""
    state.last_response_excerpt = ""
    state.status = SyncStatus.PENDING
    state.save()
    return True, f"Deleted remote appointment from {target}.", False


def unlink_remote_appointment(
    appointment: Appointment,
    target: str,
) -> tuple[bool, str]:
    """
    Remove terminator's local tracking for an appointment on one target without
    calling the target website, so the appointment can be synced as a new entry.
    """
    state = TargetSyncState.objects.filter(appointment=appointment, target=target).first()
    if not state or (
        not state.remote_id
        and state.status == SyncStatus.PENDING
        and not state.last_error
        and not state.last_synced_hash
    ):
        return True, f"No tracked remote link for {target}."

    old_id = state.remote_id
    state.remote_id = ""
    state.last_synced_hash = ""
    state.last_synced_at = None
    state.last_error = ""
    state.last_response_excerpt = ""
    state.status = SyncStatus.PENDING
    state.save()
    if old_id:
        return (
            True,
            f"Removed remote link ({old_id}) for {target} from terminator. You can now sync it as a new appointment.",
        )
    return True, f"Reset sync state for {target} in terminator."


def verify_remote_appointment(
    appointment: Appointment,
    target: str,
    *,
    auth_state: dict | None = None,
) -> tuple[bool, str, bool]:
    """Check whether a terminator-created remote appointment still exists on the target."""
    state = TargetSyncState.objects.filter(appointment=appointment, target=target).first()
    if not state or not state.remote_id:
        return False, "No remote appointment ID tracked yet.", False

    if auth_state is None:
        auth_state, err = _load_auth_state_checked(target)
        if auth_state is None:
            return False, err, True

    res = get_adapter(target).verify_remote(auth_state, state.remote_id)
    if res.auth_expired:
        session = get_or_create_session(target)
        refreshed = _try_refresh_auth_state(target, session, auth_state)
        if refreshed is not None:
            res = get_adapter(target).verify_remote(refreshed, state.remote_id)
    state.last_checked_at = timezone.now()
    if res.auth_expired:
        _mark_session_expired(target, res.error or "Session expired.")
        state.last_error = res.error
        state.save(update_fields=["last_checked_at", "last_error"])
        return False, res.error, True
    if res.exists is True:
        state.last_error = ""
        state.save(update_fields=["last_checked_at", "last_error"])
        return True, f"Confirmed remote ID {state.remote_id} exists on {target}.", False
    if res.exists is False:
        old_id = state.remote_id
        state.remote_id = ""
        state.last_synced_hash = ""
        state.status = SyncStatus.OUT_OF_SYNC
        state.last_error = (
            f"Remote ID {old_id} was not found on {target}; cleared for re-sync."
        )
        state.save(
            update_fields=[
                "remote_id",
                "last_synced_hash",
                "status",
                "last_error",
                "last_checked_at",
            ]
        )
        return False, state.last_error, False

    state.last_error = res.error
    state.save(update_fields=["last_checked_at", "last_error"])
    return False, res.error, False


@dataclass
class BatchSyncSummary:
    synced: int = 0
    failed: int = 0
    skipped: int = 0
    aborted_targets: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def sync_appointments_batch(
    appointments: list[Appointment],
    *,
    targets: list[str] | None = None,
    only_needed: bool = True,
) -> BatchSyncSummary:
    """
    Pre-flight auth check per target, then sequentially sync eligible appointments.
    Aborts a target immediately on auth failure so credentials/sessions are never hammered.
    """
    target_list = targets if targets is not None else enabled_targets()
    summary = BatchSyncSummary()
    active_auth: dict[str, dict] = {}
    now = timezone.now()

    if targets is None:
        needed_targets: list[str] = []
        has_eligible = False
        for appt in appointments:
            if not appt.is_eligible_for_sync(now=now):
                continue
            has_eligible = True
            for t in appt.active_targets(target_list):
                if only_needed:
                    st = TargetSyncState.objects.filter(appointment=appt, target=t).first()
                    if st and st.status in (SyncStatus.SYNCED, SyncStatus.PENDING_DELETE):
                        continue
                if t not in needed_targets:
                    needed_targets.append(t)
        if not has_eligible:
            summary.skipped = len(appointments)
            return summary
    else:
        needed_targets = list(target_list)

    aborted_errors: dict[str, str] = {}
    for target in needed_targets:
        session = check_target_session(target)
        if session.auth_status != AuthStatus.CONNECTED:
            err_msg = session.last_error or session.get_auth_status_display()
            summary.aborted_targets.append(target)
            aborted_errors[target] = err_msg
            summary.errors.append(f"{target}: {err_msg}")
            continue
        auth_state, err = _load_auth_state_checked(target)
        if auth_state is None:
            summary.aborted_targets.append(target)
            aborted_errors[target] = err
            summary.errors.append(f"{target}: {err}")
            continue
        active_auth[target] = auth_state

    delay = max(0.0, float(settings.SYNC_REQUEST_DELAY_SECONDS))
    first_request = True

    for appt in appointments:
        if not appt.is_eligible_for_sync(now=now):
            summary.skipped += 1
            continue
        appt_targets = (
            appt.active_targets(target_list) if targets is None else target_list
        )
        for target in appt_targets:
            state = TargetSyncState.objects.filter(appointment=appt, target=target).first()
            if only_needed and state and state.status in (SyncStatus.SYNCED, SyncStatus.PENDING_DELETE):
                continue
            if state and state.status == SyncStatus.PENDING_DELETE:
                summary.skipped += 1
                continue
            if target not in active_auth:
                if target in aborted_errors:
                    if state is None:
                        state = TargetSyncState.objects.create(
                            appointment=appt,
                            target=target,
                            status=SyncStatus.ERROR,
                            last_error=aborted_errors[target],
                            last_checked_at=now,
                        )
                    else:
                        state.status = SyncStatus.ERROR
                        state.last_error = aborted_errors[target]
                        state.last_checked_at = now
                        state.save(
                            update_fields=["status", "last_error", "last_checked_at"]
                        )
                    summary.failed += 1
                continue
            if not first_request and delay > 0:
                time.sleep(delay)
            first_request = False

            ok, msg, auth_expired = sync_appointment_to_target(
                appt, target, auth_state=active_auth[target]
            )
            if ok:
                summary.synced += 1
            else:
                summary.failed += 1
                summary.errors.append(f"{appt.title} -> {target}: {msg}")
                if auth_expired:
                    summary.aborted_targets.append(target)
                    aborted_errors[target] = msg
                    active_auth.pop(target, None)

    return summary


@dataclass
class BatchVerifySummary:
    verified: int = 0
    missing: int = 0
    failed: int = 0
    skipped: int = 0
    aborted_targets: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def verify_appointments_batch(
    appointments: list[Appointment],
    *,
    targets: list[str] | None = None,
) -> BatchVerifySummary:
    """
    Pre-flight auth check per target, then sequentially verify existence of
    terminator-created remote appointments without comparing contents.
    Missing remote appointments have their remote_id cleared and status set to out_of_sync.
    """
    target_list = targets if targets is not None else enabled_targets()
    summary = BatchVerifySummary()
    active_auth: dict[str, dict] = {}

    appt_ids = [a.pk for a in appointments]
    needed_targets = [
        t
        for t in target_list
        if TargetSyncState.objects.filter(appointment_id__in=appt_ids, target=t)
        .exclude(remote_id="")
        .exists()
    ]
    if not needed_targets:
        summary.skipped = len(appointments)
        return summary

    for target in needed_targets:
        session = check_target_session(target)
        if session.auth_status != AuthStatus.CONNECTED:
            summary.aborted_targets.append(target)
            summary.errors.append(
                f"{target}: {session.last_error or session.get_auth_status_display()}"
            )
            continue
        auth_state, err = _load_auth_state_checked(target)
        if auth_state is None:
            summary.aborted_targets.append(target)
            summary.errors.append(f"{target}: {err}")
            continue
        active_auth[target] = auth_state

    if not active_auth:
        return summary

    delay = max(0.0, float(settings.SYNC_REQUEST_DELAY_SECONDS))
    first_request = True

    for appt in appointments:
        for target in list(active_auth.keys()):
            state = TargetSyncState.objects.filter(appointment=appt, target=target).first()
            if not state or not state.remote_id:
                summary.skipped += 1
                continue
            if not first_request and delay > 0:
                time.sleep(delay)
            first_request = False

            res = get_adapter(target).verify_remote(active_auth[target], state.remote_id)
            if res.auth_expired:
                session = get_or_create_session(target)
                refreshed = _try_refresh_auth_state(target, session, active_auth[target])
                if refreshed is not None:
                    active_auth[target] = refreshed
                    res = get_adapter(target).verify_remote(refreshed, state.remote_id)

            state.last_checked_at = timezone.now()
            if res.auth_expired:
                _mark_session_expired(target, res.error or "Session expired.")
                state.last_error = res.error or "Session expired."
                state.save(update_fields=["last_checked_at", "last_error"])
                summary.failed += 1
                summary.aborted_targets.append(target)
                summary.errors.append(f"{appt.title} -> {target}: {state.last_error}")
                active_auth.pop(target, None)
                if not active_auth:
                    return summary
                continue

            if res.exists is True:
                state.last_error = ""
                state.save(update_fields=["last_checked_at", "last_error"])
                summary.verified += 1
            elif res.exists is False:
                old_id = state.remote_id
                state.remote_id = ""
                state.last_synced_hash = ""
                state.status = SyncStatus.OUT_OF_SYNC
                state.last_error = (
                    f"Remote ID {old_id} was not found on {target}; cleared for re-sync."
                )
                state.save(
                    update_fields=[
                        "remote_id",
                        "last_synced_hash",
                        "status",
                        "last_error",
                        "last_checked_at",
                    ]
                )
                summary.missing += 1
            else:
                state.last_error = res.error
                state.save(update_fields=["last_checked_at", "last_error"])
                summary.failed += 1
                summary.errors.append(f"{appt.title} -> {target}: {res.error}")

    return summary


@dataclass
class BatchDeleteSummary:
    deleted: int = 0
    failed: int = 0
    skipped: int = 0
    aborted_targets: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def delete_appointments_batch(
    appointments: list[Appointment],
    *,
    targets: list[str] | None = None,
) -> BatchDeleteSummary:
    """
    Pre-flight auth check per target, then sequentially delete terminator-created
    remote appointments for the selected items.
    """
    target_list = targets if targets is not None else enabled_targets()
    summary = BatchDeleteSummary()
    active_auth: dict[str, dict] = {}

    if targets is None:
        appt_ids = [a.pk for a in appointments]
        needed_targets = [
            t
            for t in target_list
            if TargetSyncState.objects.filter(
                appointment_id__in=appt_ids, target=t
            )
            .exclude(remote_id="")
            .exists()
        ]
    else:
        needed_targets = list(target_list)

    if not needed_targets:
        summary.skipped = len(appointments)
        return summary

    for target in needed_targets:
        session = check_target_session(target)
        if session.auth_status != AuthStatus.CONNECTED:
            summary.aborted_targets.append(target)
            summary.errors.append(
                f"{target}: {session.last_error or session.get_auth_status_display()}"
            )
            continue
        auth_state, err = _load_auth_state_checked(target)
        if auth_state is None:
            summary.aborted_targets.append(target)
            summary.errors.append(f"{target}: {err}")
            continue
        active_auth[target] = auth_state

    if not active_auth:
        return summary

    delay = max(0.0, float(settings.SYNC_REQUEST_DELAY_SECONDS))
    first_request = True

    for appt in appointments:
        for target in list(active_auth.keys()):
            state = TargetSyncState.objects.filter(appointment=appt, target=target).first()
            if not state or not state.remote_id:
                summary.skipped += 1
                continue
            if not first_request and delay > 0:
                time.sleep(delay)
            first_request = False

            ok, msg, auth_expired = delete_appointment_from_target(
                appt, target, auth_state=active_auth[target]
            )
            if ok:
                summary.deleted += 1
            else:
                summary.failed += 1
                summary.errors.append(f"{appt.title} -> {target}: {msg}")
                if auth_expired:
                    summary.aborted_targets.append(target)
                    active_auth.pop(target, None)
                    if not active_auth:
                        return summary

    return summary


def apply_auto_match_rules_to_unassigned() -> tuple[int, int]:
    """
    Apply existing EventProfile auto-match rules (and series defaults) to unassigned appointments.
    Returns (matched_count, drift_updated_count).
    """
    profiles = list(EventProfile.objects.all().order_by("name"))
    series_defaults: dict[str, EventProfile] = {}
    for prof in profiles:
        if prof.is_default_for_series:
            for uid in (
                Appointment.objects.filter(profile=prof)
                .exclude(recurring_event_id="")
                .values_list("recurring_event_id", flat=True)
                .distinct()
            ):
                series_defaults.setdefault(uid, prof)

    matched = 0
    drift_changed = 0
    unassigned = list(Appointment.objects.filter(profile__isnull=True))
    for appt in unassigned:
        chosen = None
        if appt.recurring_event_id and appt.recurring_event_id in series_defaults:
            chosen = series_defaults[appt.recurring_event_id]
        else:
            for prof in profiles:
                if prof.matches_title(appt.title):
                    chosen = prof
                    break
        if chosen is not None:
            appt.profile = chosen
            appt.save(update_fields=["profile", "updated_at"])
            matched += 1
            drift_changed += update_drift_states(appt)
    return matched, drift_changed


def dismiss_pending_delete(appointments: list[Appointment]) -> tuple[int, int]:
    """
    Clear PENDING_DELETE flags on TargetSyncState rows that have no remote_id
    (or reset them to PENDING). Returns (cleared_states, skipped_with_remote_id).
    """
    cleared = 0
    skipped_remote = 0
    for appt in appointments:
        for st in TargetSyncState.objects.filter(
            appointment=appt, status=SyncStatus.PENDING_DELETE
        ):
            if st.remote_id:
                skipped_remote += 1
                continue
            st.status = SyncStatus.PENDING
            st.last_error = ""
            st.save(update_fields=["status", "last_error"])
            cleared += 1
    return cleared, skipped_remote
