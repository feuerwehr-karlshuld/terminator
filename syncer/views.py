"""Web UI views for terminator."""
from __future__ import annotations

import json
import os
from datetime import datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.files.base import ContentFile
from django.db.models import Count, Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils._os import safe_join
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from .backup import (
    BackupImportError,
    export_database_json,
    import_database_json,
    redownload_missing_images,
)
from .forms import AppointmentEditForm, EventProfileForm, ManualAppointmentForm, TargetLoginForm
from .gcal import GCalImportError, refresh_from_gcal, update_drift_states
from .hashing import build_payload
from .images import (
    browse_filer,
    clear_owner_image,
    download_image_for_owner,
    fetch_filer_proxy,
)
from .models import (
    Appointment,
    EventProfile,
    SyncStatus,
    TargetChoice,
    TargetSyncState,
)
from .services import (
    apply_auto_match_rules_to_unassigned,
    check_target_session,
    delete_appointment_from_target,
    delete_appointments_batch,
    dismiss_pending_delete,
    enabled_targets,
    get_or_create_session,
    is_json_api_target,
    propagate_profile_drift,
    refresh_target_session,
    sign_in_target,
    sign_out_target,
    sync_appointment_to_target,
    sync_appointments_batch,
    unlink_remote_appointment,
    verify_appointments_batch,
    verify_remote_appointment,
)


def _window_start_utc() -> datetime:
    local_tz = ZoneInfo(settings.TIME_ZONE)
    today_local = timezone.localtime(timezone.now(), local_tz).date()
    window_start = today_local - timedelta(days=settings.SYNC_PAST_DAYS)
    return datetime.combine(window_start, time.min, tzinfo=local_tz).astimezone(
        dt_timezone.utc
    )


def _safe_next_url(request, fallback: str) -> str:
    candidate = (request.POST.get("next") or request.GET.get("next") or "").strip()
    if candidate and url_has_allowed_host_and_scheme(
        url=candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return candidate
    return fallback


def _build_target_cell(appt: Appointment, target: str, states_map: dict[tuple[int, str], TargetSyncState]) -> dict:
    st = states_map.get((appt.pk, target))
    return {
        "target": target,
        "label": TargetChoice(target).label,
        "state": st,
        "status": st.status if st else SyncStatus.PENDING,
        "status_label": st.get_status_display() if st else "Pending",
        "remote_id": st.remote_id if st else "",
        "remote_url": st.remote_url if st else "",
        "last_synced_at": st.last_synced_at if st else None,
        "last_error": st.last_error if st else "",
    }


def _attach_target_states(appointments: list[Appointment], targets: list[str]) -> list[dict]:
    ids = [a.pk for a in appointments]
    states_map: dict[tuple[int, str], TargetSyncState] = {}
    for st in TargetSyncState.objects.filter(appointment_id__in=ids, target__in=targets):
        states_map[(st.appointment_id, st.target)] = st

    has_cms = TargetChoice.DJANGO_CMS in targets
    has_heimat = (
        TargetChoice.JSON_API in targets or TargetChoice.JSON_API_JUGEND in targets
    )

    rows = []
    for appt in appointments:
        cms_cell = (
            _build_target_cell(appt, TargetChoice.DJANGO_CMS, states_map)
            if has_cms
            else None
        )
        heimat_cell = None
        if has_heimat:
            selected_heimat = appt.resolved_heimat_info_target
            other_heimat = (
                TargetChoice.JSON_API
                if selected_heimat == TargetChoice.JSON_API_JUGEND
                else TargetChoice.JSON_API_JUGEND
            )
            heimat_cell = _build_target_cell(appt, selected_heimat, states_map)
            heimat_cell["account_label"] = appt.resolved_heimat_info_target_label
            heimat_cell["is_jugend"] = selected_heimat == TargetChoice.JSON_API_JUGEND
            heimat_cell["push_enabled"] = appt.resolved_heimat_info_push
            other_st = states_map.get((appt.pk, other_heimat))
            heimat_cell["other_state"] = (
                other_st if other_st and other_st.remote_id else None
            )
        is_pending_delete = any(
            cell is not None and cell["status"] == SyncStatus.PENDING_DELETE
            for cell in (cms_cell, heimat_cell)
        )
        rows.append(
            {
                "appointment": appt,
                "cms_cell": cms_cell,
                "heimat_cell": heimat_cell,
                "is_pending_delete": is_pending_delete,
            }
        )
    return rows


@login_required
def appointments_list(request):
    targets = enabled_targets()
    window_start_utc = _window_start_utc()
    filter_name = request.GET.get("filter", "upcoming").strip()
    query = request.GET.get("q", "").strip()
    profile_filter = request.GET.get("profile", "").strip()

    qs = Appointment.objects.select_related("profile").prefetch_related("sync_states")
    upcoming_qs = qs.filter(start_at__gte=window_start_utc)
    needs_sync_ids = [
        appt.pk
        for appt in upcoming_qs.filter(
            sync_enabled=True,
            missing_from_source=False,
            source_status=Appointment.SOURCE_CONFIRMED,
        )
        .select_related("profile")
        .prefetch_related("sync_states")
        if any(
            (st := next((s for s in appt.sync_states.all() if s.target == t), None))
            is None
            or st.status not in (SyncStatus.SYNCED, SyncStatus.PENDING_DELETE)
            for t in appt.active_targets(targets)
        )
    ]
    needs_sync_qs = upcoming_qs.filter(pk__in=needs_sync_ids)

    if filter_name == "all":
        filtered_qs = qs
    elif filter_name == "out_of_sync":
        filtered_qs = needs_sync_qs
    elif filter_name == "no_profile":
        filtered_qs = upcoming_qs.filter(profile__isnull=True)
    elif filter_name == "errors":
        filtered_qs = qs.filter(sync_states__status=SyncStatus.ERROR).distinct()
    elif filter_name == "pending_delete":
        filtered_qs = qs.filter(sync_states__status=SyncStatus.PENDING_DELETE).distinct()
    elif filter_name == "dont_sync":
        filtered_qs = qs.filter(sync_enabled=False)
    else:
        filter_name = "upcoming"
        filtered_qs = upcoming_qs

    if profile_filter.isdigit():
        filtered_qs = filtered_qs.filter(profile_id=int(profile_filter))

    if query:
        filtered_qs = filtered_qs.filter(
            Q(title__icontains=query)
            | Q(location__icontains=query)
            | Q(profile__name__icontains=query)
        )

    total_matching = filtered_qs.count()
    appointments = list(filtered_qs.order_by("start_at", "title")[:500])
    rows = _attach_target_states(appointments, targets)

    stats = {
        "upcoming": upcoming_qs.count(),
        "out_of_sync": needs_sync_qs.count(),
        "synced": TargetSyncState.objects.filter(
            target__in=targets, status=SyncStatus.SYNCED
        ).count(),
        "errors": TargetSyncState.objects.filter(
            target__in=targets, status=SyncStatus.ERROR
        ).count(),
        "pending_delete": TargetSyncState.objects.filter(
            target__in=targets, status=SyncStatus.PENDING_DELETE
        ).count(),
    }

    sessions = [get_or_create_session(t) for t in targets]
    profiles = EventProfile.objects.all().order_by("name")

    return render(
        request,
        "syncer/appointments.html",
        {
            "rows": rows,
            "targets": targets,
            "has_cms": TargetChoice.DJANGO_CMS in targets,
            "has_heimat": (
                TargetChoice.JSON_API in targets or TargetChoice.JSON_API_JUGEND in targets
            ),
            "sessions": sessions,
            "profiles": profiles,
            "stats": stats,
            "filter_name": filter_name,
            "profile_filter": profile_filter,
            "query": query,
            "total_matching": total_matching,
            "truncated": total_matching > 500,
            "active_nav": "appointments",
        },
    )


def _unique_profile_name(base_name: str) -> str:
    clean = (base_name or "").strip() or "Event Profile"
    candidate = clean[:120]
    if not EventProfile.objects.filter(name=candidate).exists():
        return candidate
    idx = 2
    while True:
        suffix = f" ({idx})"
        candidate = f"{clean[: 120 - len(suffix)]}{suffix}"
        if not EventProfile.objects.filter(name=candidate).exists():
            return candidate
        idx += 1


@login_required
def appointment_create(request):
    if request.method == "POST":
        form = ManualAppointmentForm(request.POST)
        if form.is_valid():
            appt = form.save()
            msg = f"Created appointment '{appt.title}'."
            if appt.profile:
                msg += f" Linked profile '{appt.profile.name}'."
            messages.success(request, msg)
            return redirect("appointment_detail", pk=appt.pk)
    else:
        form = ManualAppointmentForm()
    return render(
        request,
        "syncer/appointment_form.html",
        {
            "form": form,
            "appointment": None,
            "active_nav": "appointments",
        },
    )


@login_required
def appointment_edit(request, pk: int):
    appt = get_object_or_404(Appointment, pk=pk)
    if not appt.is_manual:
        messages.error(
            request,
            "Google Calendar appointments cannot have their source fields edited directly. Use Overrides on the detail page.",
        )
        return redirect("appointment_detail", pk=appt.pk)

    if request.method == "POST":
        form = ManualAppointmentForm(request.POST, instance=appt)
        if form.is_valid():
            appt = form.save()
            changed = update_drift_states(appt)
            msg = f"Updated appointment '{appt.title}'."
            if changed:
                msg += f" Marked {changed} target(s) as out of sync."
            messages.success(request, msg)
            return redirect("appointment_detail", pk=appt.pk)
    else:
        form = ManualAppointmentForm(instance=appt)
    return render(
        request,
        "syncer/appointment_form.html",
        {
            "form": form,
            "appointment": appt,
            "active_nav": "appointments",
        },
    )


@login_required
@require_POST
def appointment_delete(request, pk: int):
    appt = get_object_or_404(Appointment, pk=pk)
    if not appt.is_manual:
        messages.error(
            request,
            "Only manually created appointments can be deleted locally.",
        )
        return redirect("appointment_detail", pk=appt.pk)

    if appt.sync_states.exclude(remote_id="").exists():
        messages.error(
            request,
            "Delete this appointment from target websites first before deleting it locally.",
        )
        return redirect("appointment_detail", pk=appt.pk)

    title = appt.title
    appt.delete()
    messages.success(request, f"Deleted manual appointment '{title}'.")
    return redirect("appointments_list")


@login_required
def appointment_detail(request, pk: int):
    appt = get_object_or_404(Appointment.objects.select_related("profile"), pk=pk)
    targets = enabled_targets()

    if request.method == "POST":
        action = request.POST.get("action", "save_settings").strip()
        form = AppointmentEditForm(request.POST, instance=appt)
        if form.is_valid():
            if action == "save_as_new_profile":
                draft = form.save(commit=False)
                requested_name = (request.POST.get("new_profile_name") or "").strip()
                if requested_name and EventProfile.objects.filter(name=requested_name[:120]).exists():
                    messages.error(
                        request,
                        f"A profile named '{requested_name[:120]}' already exists. Choose another name.",
                    )
                else:
                    profile_name = (
                        requested_name[:120]
                        if requested_name
                        else _unique_profile_name(draft.resolved_title)
                    )
                    duration_mins = (
                        draft.profile.default_duration_minutes if draft.profile else None
                    )
                    if (
                        not draft.resolved_all_day
                        and draft.resolved_end_at
                        and draft.resolved_end_at > draft.resolved_start_at
                    ):
                        duration_mins = int(
                            (draft.resolved_end_at - draft.resolved_start_at).total_seconds() // 60
                        )
                    new_profile = EventProfile.objects.create(
                        name=profile_name,
                        override_title=draft.override_title.strip(),
                        subtitle=draft.resolved_subtitle,
                        location=draft.resolved_location,
                        text=draft.resolved_text,
                        default_duration_minutes=duration_mins,
                        target_meta=dict(draft.profile.target_meta or {}) if draft.profile else {},
                        heimat_info_target=draft.resolved_heimat_info_target,
                        heimat_info_push=draft.resolved_heimat_info_push,
                        image_url=draft.resolved_image_url,
                        django_cms_filer_id=draft.resolved_django_cms_filer_id,
                        image_text=draft.resolved_image_text,
                    )
                    if draft.override_image_file:
                        with draft.override_image_file.open("rb") as fh:
                            new_profile.image_file.save(
                                os.path.basename(draft.override_image_file.name),
                                ContentFile(fh.read()),
                                save=False,
                            )
                        new_profile.image_sha256 = draft.override_image_sha256
                        new_profile.image_source_url = draft.override_image_source_url
                        new_profile.save()
                    elif new_profile.image_url or new_profile.django_cms_filer_id:
                        download_image_for_owner(new_profile, is_override=False)

                    draft.profile = new_profile
                    draft.override_title = ""
                    draft.override_subtitle = ""
                    draft.override_location = ""
                    draft.override_text = ""
                    draft.override_image_url = ""
                    draft.override_django_cms_filer_id = ""
                    draft.override_image_text = ""
                    draft.override_heimat_info_target = ""
                    draft.override_heimat_info_push = None
                    clear_owner_image(draft, is_override=True)
                    draft.save()
                    changed = update_drift_states(draft)
                    msg = f"Saved new profile '{new_profile.name}' and linked it to this appointment."
                    if changed:
                        msg += f" Marked {changed} target(s) as out of sync."
                    messages.success(request, msg)
                    return redirect("appointment_detail", pk=draft.pk)
            elif action == "update_profile":
                draft = form.save(commit=False)
                target_profile = draft.profile
                if target_profile is None:
                    messages.error(
                        request,
                        "No profile is selected. Choose a profile or use 'Save as new profile'.",
                    )
                else:
                    old_prof_url = target_profile.image_url
                    old_prof_filer_id = target_profile.django_cms_filer_id
                    target_profile.override_title = draft.override_title.strip()
                    target_profile.subtitle = draft.resolved_subtitle
                    target_profile.location = draft.resolved_location
                    target_profile.text = draft.resolved_text
                    target_profile.image_url = draft.resolved_image_url
                    target_profile.django_cms_filer_id = draft.resolved_django_cms_filer_id
                    target_profile.image_text = draft.resolved_image_text
                    target_profile.heimat_info_target = draft.resolved_heimat_info_target
                    target_profile.heimat_info_push = draft.resolved_heimat_info_push
                    if (
                        not draft.resolved_all_day
                        and draft.resolved_end_at
                        and draft.resolved_end_at > draft.resolved_start_at
                    ):
                        target_profile.default_duration_minutes = int(
                            (draft.resolved_end_at - draft.resolved_start_at).total_seconds() // 60
                        )
                    if draft.override_image_file:
                        if target_profile.image_file:
                            target_profile.image_file.delete(save=False)
                        with draft.override_image_file.open("rb") as fh:
                            target_profile.image_file.save(
                                os.path.basename(draft.override_image_file.name),
                                ContentFile(fh.read()),
                                save=False,
                            )
                        target_profile.image_sha256 = draft.override_image_sha256
                        target_profile.image_source_url = draft.override_image_source_url
                    target_profile.save()
                    if (
                        (target_profile.image_url or target_profile.django_cms_filer_id)
                        and (
                            target_profile.image_url != old_prof_url
                            or target_profile.django_cms_filer_id != old_prof_filer_id
                            or not target_profile.image_file
                        )
                    ):
                        ok_dl, dl_msg = download_image_for_owner(target_profile, is_override=False)
                        if not ok_dl and dl_msg:
                            messages.warning(request, dl_msg)
                    elif not target_profile.image_url and not target_profile.django_cms_filer_id and target_profile.image_file:
                        clear_owner_image(target_profile, is_override=False)
                        target_profile.save()

                    draft.override_title = ""
                    draft.override_subtitle = ""
                    draft.override_location = ""
                    draft.override_text = ""
                    draft.override_image_url = ""
                    draft.override_django_cms_filer_id = ""
                    draft.override_image_text = ""
                    draft.override_heimat_info_target = ""
                    draft.override_heimat_info_push = None
                    clear_owner_image(draft, is_override=True)
                    draft.save()
                    changed = propagate_profile_drift(target_profile)
                    msg = f"Updated profile '{target_profile.name}'."
                    if changed:
                        msg += f" Marked {changed} linked target(s) as out of sync."
                    messages.success(request, msg)
                    return redirect("appointment_detail", pk=draft.pk)
            else:
                old_ov_url = appt.override_image_url
                old_ov_filer_id = appt.override_django_cms_filer_id
                draft = form.save(commit=False)
                if draft.profile:
                    if draft.override_title.strip() == draft.profile.override_title.strip():
                        draft.override_title = ""
                    if draft.override_subtitle.strip() == draft.profile.subtitle.strip():
                        draft.override_subtitle = ""
                    if draft.override_location.strip() == draft.profile.location.strip():
                        draft.override_location = ""
                    if draft.override_text.strip() == draft.profile.text.strip():
                        draft.override_text = ""
                    if (
                        draft.override_image_url.strip() == draft.profile.image_url.strip()
                        and draft.override_django_cms_filer_id.strip()
                        == draft.profile.django_cms_filer_id.strip()
                    ):
                        draft.override_image_url = ""
                        draft.override_django_cms_filer_id = ""
                        clear_owner_image(draft, is_override=True)
                    if draft.override_image_text.strip() == draft.profile.image_text.strip():
                        draft.override_image_text = ""
                    if draft.override_heimat_info_target == draft.profile.heimat_info_target:
                        draft.override_heimat_info_target = ""
                    if draft.override_heimat_info_push == draft.profile.heimat_info_push:
                        draft.override_heimat_info_push = None
                draft.save()
                if draft.override_image_url.strip() or draft.override_django_cms_filer_id.strip():
                    if (
                        draft.override_image_url != old_ov_url
                        or draft.override_django_cms_filer_id != old_ov_filer_id
                        or not draft.override_image_file
                    ):
                        ok_dl, dl_msg = download_image_for_owner(draft, is_override=True)
                        if ok_dl and dl_msg:
                            messages.success(request, dl_msg)
                        elif dl_msg:
                            messages.warning(request, dl_msg)
                    if draft.override_image_url and not draft.override_django_cms_filer_id:
                        messages.warning(
                            request,
                            "No Filer ID found in this URL. feuerwehr-karlshuld.de requires the /admin/filer/image/<id>/change/ URL or a numeric Filer ID.",
                        )
                elif draft.override_image_file:
                    clear_owner_image(draft, is_override=True)
                    draft.save()

                appt = draft
                changed = update_drift_states(appt)
                if changed:
                    messages.info(
                        request,
                        f"Saved changes. Marked {changed} target(s) as out of sync — click Sync to publish.",
                    )
                else:
                    messages.success(request, "Saved appointment settings.")
                return redirect("appointment_detail", pk=appt.pk)
    else:
        form = AppointmentEditForm(instance=appt)

    active_target_set = set(appt.active_targets(targets))
    target_cards = []
    for target in targets:
        state = TargetSyncState.objects.filter(appointment=appt, target=target).first()
        is_active = target in active_target_set
        if not is_active and (not state or not state.remote_id):
            continue
        payload = build_payload(appt, target)
        preview = (
            payload.django_cms_preview()
            if target == TargetChoice.DJANGO_CMS
            else payload.json_api_preview()
        )
        session = get_or_create_session(target)
        target_cards.append(
            {
                "target": target,
                "label": TargetChoice(target).label,
                "is_active": is_active,
                "state": state,
                "status": state.status if state else SyncStatus.PENDING,
                "status_label": state.get_status_display() if state else "Pending",
                "payload_hash": payload.payload_hash()[:12],
                "preview": preview,
                "session": session,
            }
        )

    profiles_data = {
        str(p.pk): {
            "override_title": p.override_title,
            "subtitle": p.subtitle,
            "location": p.location,
            "text": p.text,
            "default_duration_minutes": p.default_duration_minutes,
            "image_url": p.image_url,
            "django_cms_filer_id": p.django_cms_filer_id,
            "image_text": p.image_text,
            "heimat_info_target": p.heimat_info_target,
            "heimat_info_push": p.heimat_info_push,
        }
        for p in EventProfile.objects.all()
    }

    return render(
        request,
        "syncer/appointment_detail.html",
        {
            "appointment": appt,
            "form": form,
            "target_cards": target_cards,
            "profiles_data": profiles_data,
            "active_nav": "appointments",
        },
    )


@login_required
@require_POST
def refresh_calendar_view(request):
    try:
        res = refresh_from_gcal()
    except GCalImportError as exc:
        messages.error(request, f"Google Calendar refresh failed: {exc}")
        return redirect("appointments_list")

    summary = (
        f"Calendar refreshed: {res.total_seen} seen "
        f"({res.created} new, {res.updated} updated, {res.unchanged} unchanged"
    )
    if res.marked_out_of_sync:
        summary += f", {res.marked_out_of_sync} marked out of sync"
    if res.marked_pending_delete:
        summary += f", {res.marked_pending_delete} marked pending delete"
    summary += "). Nothing was pushed to target websites."
    if res.warning:
        messages.warning(request, res.warning)
    else:
        messages.success(request, summary)
    return redirect("appointments_list")


@login_required
@require_POST
def sync_single_view(request, pk: int):
    appt = get_object_or_404(Appointment, pk=pk)
    target = request.POST.get("target", "").strip()
    target_list = (
        [target] if target in enabled_targets() else appt.active_targets(enabled_targets())
    )
    fallback = reverse("appointment_detail", args=[appt.pk])
    next_url = _safe_next_url(request, fallback)

    if not appt.sync_enabled:
        messages.warning(request, "Sync is disabled for this appointment.")
        return redirect(next_url)

    had_auth_error = False
    for t in target_list:
        ok, msg, auth_expired = sync_appointment_to_target(appt, t)
        if ok:
            messages.success(request, msg)
        elif auth_expired:
            had_auth_error = True
            messages.error(request, f"{TargetChoice(t).label}: {msg}")
        else:
            messages.error(request, f"{TargetChoice(t).label}: {msg}")

    if had_auth_error:
        return redirect(f"{reverse('connections')}?next={next_url}")
    return redirect(next_url)


@login_required
@require_POST
def sync_all_view(request):
    window_start_utc = _window_start_utc()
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
    if summary.synced:
        messages.success(request, f"Synced {summary.synced} appointment target(s).")
    if summary.failed:
        messages.error(request, f"{summary.failed} target sync(s) failed.")
    if summary.aborted_targets:
        labels = ", ".join(TargetChoice(t).label for t in summary.aborted_targets)
        messages.warning(
            request,
            f"Skipped/aborted due to authentication on: {labels}. Sign in on Connections.",
        )
    for err in summary.errors[:5]:
        messages.error(request, err)
    if not summary.synced and not summary.failed and not summary.aborted_targets:
        messages.info(request, "All eligible appointments are already up to date.")
    return redirect("appointments_list")


def _flash_verify_summary(request, summary) -> None:
    if summary.verified:
        messages.success(
            request, f"Verified {summary.verified} remote appointment(s) exist."
        )
    if summary.missing:
        messages.warning(
            request,
            f"{summary.missing} remote appointment(s) were not found and were marked Out of sync for re-sync.",
        )
    if summary.failed:
        messages.error(request, f"{summary.failed} remote check(s) failed.")
    if summary.aborted_targets:
        labels = ", ".join(TargetChoice(t).label for t in summary.aborted_targets)
        messages.warning(
            request,
            f"Skipped/aborted check due to authentication on: {labels}. Sign in on Connections.",
        )
    for err in summary.errors[:5]:
        messages.error(request, err)
    if (
        not summary.verified
        and not summary.missing
        and not summary.failed
        and not summary.aborted_targets
    ):
        messages.info(request, "No tracked remote appointments found to check.")


@login_required
@require_POST
def check_remote_all_view(request):
    window_start_utc = _window_start_utc()
    appointments = list(
        Appointment.objects.filter(start_at__gte=window_start_utc)
        .order_by("start_at", "title")
    )
    raw_target = request.POST.get("target", "").strip()
    all_enabled = enabled_targets()
    if raw_target == "heimat":
        target_list = [
            t
            for t in all_enabled
            if t in (TargetChoice.JSON_API, TargetChoice.JSON_API_JUGEND)
        ]
    elif raw_target in all_enabled:
        target_list = [raw_target]
    elif raw_target:
        messages.error(request, "Invalid or disabled target.")
        return redirect("appointments_list")
    else:
        target_list = all_enabled

    summary = verify_appointments_batch(appointments, targets=target_list)
    _flash_verify_summary(request, summary)
    return redirect(_safe_next_url(request, reverse("appointments_list")))


@login_required
@require_POST
def bulk_action_view(request):
    action = request.POST.get("action", "").strip()
    next_url = _safe_next_url(request, reverse("appointments_list"))
    ids = [int(i) for i in request.POST.getlist("appointment_ids") if i.isdigit()]
    if not ids:
        messages.warning(request, "Select at least one appointment first.")
        return redirect(next_url)

    appointments = list(
        Appointment.objects.select_related("profile")
        .filter(pk__in=ids)
        .order_by("start_at", "title")
    )
    if action == "assign_profile":
        profile_id = request.POST.get("profile_id", "").strip()
        profile = (
            get_object_or_404(EventProfile, pk=int(profile_id))
            if profile_id.isdigit()
            else None
        )
        changed = 0
        for appt in appointments:
            appt.profile = profile
            appt.save(update_fields=["profile", "updated_at"])
            changed += update_drift_states(appt)
        label = profile.name if profile else "none"
        messages.success(
            request,
            f"Assigned profile '{label}' to {len(appointments)} appointment(s) ({changed} marked out of sync).",
        )
    elif action == "sync_selected":
        summary = sync_appointments_batch(appointments, only_needed=False)
        if summary.synced:
            messages.success(request, f"Synced {summary.synced} target entry/entries.")
        if summary.failed:
            messages.error(request, f"{summary.failed} sync(s) failed.")
        if summary.aborted_targets:
            messages.warning(
                request, "Some targets were skipped due to expired authentication."
            )
        if summary.skipped and not summary.synced and not summary.failed:
            messages.info(
                request,
                f"Skipped {summary.skipped} appointment(s) (disabled/don't sync or outside sync window).",
            )
        for err in summary.errors[:5]:
            messages.error(request, err)
    elif action == "disable_sync":
        Appointment.objects.filter(pk__in=ids).update(sync_enabled=False)
        messages.success(
            request,
            f"Marked {len(appointments)} appointment(s) as Don't sync.",
        )
    elif action == "enable_sync":
        Appointment.objects.filter(pk__in=ids).update(sync_enabled=True)
        for appt in appointments:
            appt.refresh_from_db()
            update_drift_states(appt)
        messages.success(
            request,
            f"Re-enabled sync for {len(appointments)} appointment(s).",
        )
    elif action == "dismiss_pending_delete":
        cleared, skipped_remote = dismiss_pending_delete(appointments)
        if cleared:
            messages.success(
                request,
                f"Dismissed {cleared} pending-delete target state(s) without remote entries.",
            )
        if skipped_remote:
            messages.warning(
                request,
                f"Skipped {skipped_remote} target state(s) that still have a remote_id — delete from target first.",
            )
        if not cleared and not skipped_remote:
            messages.info(request, "No pending-delete states found on selected appointments.")
    elif action == "check_selected":
        summary = verify_appointments_batch(appointments)
        _flash_verify_summary(request, summary)
    elif action == "delete_selected":
        summary = delete_appointments_batch(appointments)
        if summary.deleted:
            messages.success(
                request,
                f"Deleted {summary.deleted} remote target entry/entries.",
            )
        if summary.failed:
            messages.error(request, f"{summary.failed} remote deletion(s) failed.")
        if summary.aborted_targets:
            labels = ", ".join(TargetChoice(t).label for t in summary.aborted_targets)
            messages.warning(
                request,
                f"Skipped/aborted due to authentication on: {labels}. Sign in on Connections.",
            )
        if summary.skipped and not summary.deleted and not summary.failed and not summary.aborted_targets:
            messages.info(
                request,
                "No tracked remote appointments were found on the selected items.",
            )
        for err in summary.errors[:5]:
            messages.error(request, err)
    else:
        messages.warning(request, "Unknown bulk action.")
    return redirect(next_url)


@login_required
@require_POST
def delete_remote_view(request, pk: int):
    appt = get_object_or_404(Appointment, pk=pk)
    target = request.POST.get("target", "").strip()
    if target not in enabled_targets():
        messages.error(request, "Invalid target.")
        return redirect("appointment_detail", pk=appt.pk)

    ok, msg, auth_expired = delete_appointment_from_target(appt, target)
    if ok:
        messages.success(request, msg)
    else:
        messages.error(request, f"{TargetChoice(target).label}: {msg}")
        if auth_expired:
            return redirect(
                f"{reverse('connections')}?next={reverse('appointment_detail', args=[appt.pk])}"
            )
    return redirect("appointment_detail", pk=appt.pk)


@login_required
@require_POST
def unlink_remote_view(request, pk: int):
    appt = get_object_or_404(Appointment, pk=pk)
    target = request.POST.get("target", "").strip()
    if target not in enabled_targets():
        messages.error(request, "Invalid target.")
        return redirect("appointment_detail", pk=appt.pk)

    ok, msg = unlink_remote_appointment(appt, target)
    if ok:
        messages.success(request, msg)
    else:
        messages.error(request, msg)
    return redirect("appointment_detail", pk=appt.pk)


@login_required
@require_POST
def verify_remote_view(request, pk: int):
    appt = get_object_or_404(Appointment, pk=pk)
    target = request.POST.get("target", "").strip()
    if target not in enabled_targets():
        messages.error(request, "Invalid target.")
        return redirect("appointment_detail", pk=appt.pk)

    ok, msg, auth_expired = verify_remote_appointment(appt, target)
    if ok:
        messages.success(request, msg)
    else:
        messages.warning(request, msg)
        if auth_expired:
            return redirect(
                f"{reverse('connections')}?next={reverse('appointment_detail', args=[appt.pk])}"
            )
    return redirect("appointment_detail", pk=appt.pk)


@login_required
def profiles_list(request):
    profiles = EventProfile.objects.annotate(appointment_count=Count("appointments")).order_by("name")
    return render(
        request,
        "syncer/profiles.html",
        {"profiles": profiles, "active_nav": "profiles"},
    )


@login_required
def profile_edit(request, pk: int | None = None):
    profile = get_object_or_404(EventProfile, pk=pk) if pk is not None else None
    if request.method == "POST":
        old_url = profile.image_url if profile else ""
        old_filer_id = profile.django_cms_filer_id if profile else ""
        form = EventProfileForm(request.POST, instance=profile)
        if form.is_valid():
            saved = form.save()
            if saved.image_url or saved.django_cms_filer_id:
                if (
                    saved.image_url != old_url
                    or saved.django_cms_filer_id != old_filer_id
                    or not saved.image_file
                ):
                    ok_dl, dl_msg = download_image_for_owner(saved, is_override=False)
                    if ok_dl and dl_msg:
                        messages.success(request, dl_msg)
                    elif dl_msg:
                        messages.warning(request, dl_msg)
                if saved.image_url and not saved.django_cms_filer_id:
                    messages.warning(
                        request,
                        "No Filer ID found in this URL. feuerwehr-karlshuld.de requires the /admin/filer/image/<id>/change/ URL or a numeric Filer ID.",
                    )
            elif saved.image_file:
                clear_owner_image(saved, is_override=False)
                saved.save()

            changed = propagate_profile_drift(saved)
            if changed:
                messages.info(
                    request,
                    f"Saved profile '{saved.name}'. Marked {changed} linked target(s) as out of sync.",
                )
            else:
                messages.success(request, f"Saved profile '{saved.name}'.")
            return redirect("profiles_list")
    else:
        form = EventProfileForm(instance=profile)

    linked = (
        profile.appointments.order_by("start_at")[:50] if profile is not None else []
    )
    return render(
        request,
        "syncer/profile_form.html",
        {
            "form": form,
            "profile": profile,
            "linked_appointments": linked,
            "active_nav": "profiles",
        },
    )


@login_required
@require_POST
def profile_delete(request, pk: int):
    profile = get_object_or_404(EventProfile, pk=pk)
    linked = list(profile.appointments.all())
    name = profile.name
    profile.delete()
    for appt in linked:
        appt.refresh_from_db()
        update_drift_states(appt)
    messages.success(request, f"Deleted profile '{name}'.")
    return redirect("profiles_list")


@login_required
def connections_view(request):
    targets = enabled_targets()
    next_url = _safe_next_url(request, "")
    cards = []
    for target in targets:
        session = (
            refresh_target_session(target)
            if is_json_api_target(target)
            else get_or_create_session(target)
        )
        base_url = (
            settings.TARGET_DJANGO_CMS_BASE_URL
            if target == TargetChoice.DJANGO_CMS
            else settings.TARGET_JSON_API_BASE_URL
        )
        cards.append(
            {
                "target": target,
                "label": TargetChoice(target).label,
                "base_url": base_url,
                "auth_hint": (
                    "Pass-through session cookies (Fernet-encrypted, zero stored passwords)."
                    if target == TargetChoice.DJANGO_CMS
                    else "Pass-through JWT access/refresh tokens (~30m access token TTL; Fernet-encrypted, zero stored passwords)."
                ),
                "session": session,
                "form": TargetLoginForm(prefix=target),
            }
        )
    return render(
        request,
        "syncer/connections.html",
        {"cards": cards, "next_url": next_url, "active_nav": "connections"},
    )


@login_required
@require_POST
def connection_action_view(request, target: str):
    if target not in enabled_targets():
        messages.error(request, "Invalid or disabled target.")
        return redirect("connections")

    action = request.POST.get("action", "").strip()
    next_url = _safe_next_url(request, "")
    label = TargetChoice(target).label

    if action == "login":
        form = TargetLoginForm(request.POST, prefix=target)
        if not form.is_valid():
            messages.error(request, f"{label}: enter both username/email and password.")
            return redirect("connections")
        ok, msg = sign_in_target(
            target, form.cleaned_data["username"], form.cleaned_data["password"]
        )
        if ok:
            messages.success(request, f"{label}: {msg}")
            if next_url:
                return redirect(next_url)
        else:
            messages.error(request, f"{label}: {msg}")
    elif action == "check":
        session = check_target_session(target)
        if session.auth_status == "connected":
            messages.success(request, f"{label}: session is valid.")
        else:
            messages.warning(
                request,
                f"{label}: {session.get_auth_status_display()} — {session.last_error}",
            )
    elif action == "logout":
        sign_out_target(target)
        messages.info(request, f"{label}: cleared stored auth state.")
    else:
        messages.warning(request, "Unknown connection action.")

    if next_url:
        return redirect(f"{reverse('connections')}?next={next_url}")
    return redirect("connections")


@login_required
def serve_media_view(request, path: str):
    """Serve locally cached media files (login-protected) from MEDIA_ROOT."""
    try:
        full_path = safe_join(str(settings.MEDIA_ROOT), path)
    except ValueError as exc:
        raise Http404("Invalid media path.") from exc
    if not os.path.isfile(full_path):
        raise Http404("Media file not found.")
    return FileResponse(open(full_path, "rb"))


@login_required
@require_GET
def filer_browse_view(request):
    """JSON endpoint to browse django-filer folders or search globally on Feuerwehr Karlshuld."""
    folder_id = request.GET.get("folder_id", "").strip()
    query = request.GET.get("q", "").strip()
    result = browse_filer(folder_id=folder_id, query=query)
    if not result.get("ok"):
        status = 401 if result.get("auth_expired") else 502
        return JsonResponse(result, status=status)
    return JsonResponse(result)


@login_required
@require_GET
def filer_proxy_view(request):
    """Proxy django-filer thumbnails and preview images using the stored django_cms session."""
    path = request.GET.get("path", "").strip()
    content, content_type, status, err = fetch_filer_proxy(path)
    if content is None:
        return HttpResponse(err or "Unavailable", status=status, content_type="text/plain")
    resp = HttpResponse(content, content_type=content_type)
    resp["Cache-Control"] = "private, max-age=300"
    return resp


@login_required
@require_POST
def profiles_apply_rules_view(request):
    matched, drift_changed = apply_auto_match_rules_to_unassigned()
    if matched:
        messages.success(
            request,
            f"Matched {matched} unassigned appointment(s) to profiles ({drift_changed} target(s) marked out of sync).",
        )
    else:
        messages.info(request, "No unassigned appointments matched any profile auto-match rules.")
    return redirect("profiles_list")


def _missing_media_count() -> int:
    missing = 0
    for prof in EventProfile.objects.all():
        if (prof.image_url or prof.django_cms_filer_id) and not prof.has_cached_image:
            missing += 1
    for appt in Appointment.objects.all():
        if appt.override_image_url or appt.override_django_cms_filer_id:
            if not (appt.override_image_file and os.path.isfile(appt.override_image_file.path)):
                missing += 1
    return missing


@login_required
def data_management_view(request):
    cms_session = get_or_create_session(TargetChoice.DJANGO_CMS)
    return render(
        request,
        "syncer/data_management.html",
        {
            "profile_count": EventProfile.objects.count(),
            "appointment_count": Appointment.objects.count(),
            "sync_state_count": TargetSyncState.objects.count(),
            "missing_media_count": _missing_media_count(),
            "cms_connected": bool(cms_session.encrypted_auth_state),
            "active_nav": "data",
        },
    )


@login_required
@require_GET
def export_data_view(request):
    payload = export_database_json()
    stamp = timezone.localtime(timezone.now()).strftime("%Y%m%d-%H%M%S")
    resp = HttpResponse(
        json.dumps(payload, indent=2, ensure_ascii=False),
        content_type="application/json; charset=utf-8",
    )
    resp["Content-Disposition"] = f'attachment; filename="terminator-export-{stamp}.json"'
    return resp


@login_required
@require_POST
def import_data_view(request):
    mode = request.POST.get("import_mode", "").strip()
    uploaded = request.FILES.get("backup_file")
    if not uploaded:
        messages.error(request, "Choose a JSON backup file to import.")
        return redirect("data_management")
    try:
        raw_bytes = uploaded.read()
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        messages.error(request, f"Invalid JSON file: {exc}")
        return redirect("data_management")

    try:
        res = import_database_json(data, mode=mode)
    except BackupImportError as exc:
        messages.error(request, f"Import failed: {exc}")
        return redirect("data_management")

    if res.upgraded_from_version is not None:
        messages.info(
            request,
            f"Automatically migrated backup schema from v{res.upgraded_from_version} to current format.",
        )

    if res.mode == "replace_all":
        messages.success(
            request,
            f"Full import complete: {res.profiles_created} profile(s), "
            f"{res.appointments_imported} appointment(s), "
            f"{res.sync_states_imported} sync state(s) restored.",
        )
    else:
        messages.success(
            request,
            f"Profile import complete: {res.profiles_updated} updated, "
            f"{res.profiles_created} added (local-only profiles preserved; "
            f"{res.drift_marked} target(s) marked out of sync).",
        )

    if request.POST.get("redownload_images") == "1":
        dl_res = redownload_missing_images()
        if dl_res.downloaded:
            messages.success(request, f"Re-downloaded {dl_res.downloaded} missing image(s).")
        if dl_res.failed:
            messages.warning(
                request,
                f"{dl_res.failed} image(s) could not be downloaded now (they will re-download automatically on sync once Feuerwehr Karlshuld is signed in).",
            )
    return redirect("data_management")


@login_required
@require_POST
def redownload_images_view(request):
    dl_res = redownload_missing_images()
    if dl_res.downloaded:
        messages.success(request, f"Re-downloaded {dl_res.downloaded} missing image(s).")
    if dl_res.failed:
        messages.warning(
            request,
            f"{dl_res.failed} image(s) failed to download: {'; '.join(dl_res.errors[:3])}",
        )
    if not dl_res.downloaded and not dl_res.failed:
        messages.info(request, "All referenced images are already cached locally.")
    return redirect("data_management")
