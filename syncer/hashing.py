"""Canonical outgoing payload construction, safe HTML rendering, and drift hashing."""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
from typing import Any

from django.utils import timezone
from django.utils.text import slugify

from .models import Appointment, TargetChoice


def render_description_html(plain_text: str) -> str:
    """Safely render plain-text into simple HTML if it doesn't already contain HTML tags."""
    text = (plain_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    if "<" in text and ">" in text:
        return text  # Assume already HTML from rich-text editor
    paragraphs = re.split(r"\n{2,}", text)
    rendered = []
    for para in paragraphs:
        escaped = html.escape(para.strip()).replace("\n", "<br>\n")
        if escaped:
            rendered.append(f"<p>{escaped}</p>")
    return "\n".join(rendered)


_GERMAN_TRANSLIT = str.maketrans(
    {"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue"}
)


def build_django_cms_slug(title: str, start_at: datetime, all_day: bool) -> str:
    """Build a deterministic, collision-free German-friendly slug per occurrence."""
    local_start = timezone.localtime(start_at)
    suffix = local_start.strftime("%Y-%m-%d")
    base = slugify((title or "").translate(_GERMAN_TRANSLIT)) or "termin"
    max_base = 255 - len(suffix) - 1
    return f"{base[:max_base]}-{suffix}"


def format_iso_utc(dt: datetime | None, *, millis: bool = False) -> str | None:
    if dt is None:
        return None
    utc_dt = dt.astimezone(dt_timezone.utc)
    if millis:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class SyncPayload:
    """Normalized outgoing payload shared by drift hashing and target adapters."""

    target: str
    google_event_id: str
    title: str
    start_at: datetime
    end_at: datetime | None
    all_day: bool
    location: str
    subtitle: str
    text_html: str
    slug: str
    django_cms_tags: tuple[str, ...]
    django_cms_pool: tuple[str, ...]
    django_cms_filer_id: str = ""
    image_text: str = ""
    image_sha256: str = ""
    image_url: str = ""
    image_file_path: str = ""
    image_filename: str = ""
    heimat_info_push: bool = False

    def canonical_dict(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "target": self.target,
            "google_event_id": self.google_event_id,
            "title": self.title,
            "start_at": format_iso_utc(self.start_at),
            "end_at": format_iso_utc(self.end_at),
            "all_day": self.all_day,
            "location": self.location,
            "subtitle": self.subtitle,
            "text_html": self.text_html,
        }
        if self.target == TargetChoice.DJANGO_CMS:
            base["slug"] = self.slug
            base["tags"] = list(self.django_cms_tags)
            base["pool"] = list(self.django_cms_pool)
            if self.django_cms_filer_id:
                base["image"] = self.django_cms_filer_id
                if self.image_text:
                    base["image_text"] = self.image_text
        elif self.target in (TargetChoice.JSON_API, TargetChoice.JSON_API_JUGEND):
            img_marker = self.image_sha256 or self.image_url or self.django_cms_filer_id
            if img_marker:
                base["image"] = img_marker
            if self.heimat_info_push:
                base["push_notifications"] = True
        return base

    def payload_hash(self) -> str:
        encoded = json.dumps(
            self.canonical_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def django_cms_preview(self) -> dict[str, Any]:
        local_start = timezone.localtime(self.start_at)
        local_end = timezone.localtime(self.end_at) if self.end_at else None
        return {
            "titel": self.title[:255],
            "slug": self.slug,
            "start_0": local_start.strftime("%d.%m.%Y"),
            "start_1": "00:00:00" if self.all_day else local_start.strftime("%H:%M:%S"),
            "end_0": local_end.strftime("%d.%m.%Y") if (local_end and not self.all_day) else "",
            "end_1": local_end.strftime("%H:%M:%S") if (local_end and not self.all_day) else "",
            "ganztaegig": self.all_day,
            "description_text": self.subtitle,
            "body_text": self.text_html,
            "bezeichnung_adresse": self.location,
            "image": self.django_cms_filer_id,
            "image_text": self.image_text if self.django_cms_filer_id else "",
            "tags": list(self.django_cms_tags),
            "pool": list(self.django_cms_pool),
        }

    def json_api_preview(self) -> dict[str, Any]:
        content_parts = []
        if self.subtitle:
            content_parts.append(f"<p><strong>{html.escape(self.subtitle)}</strong></p>")
        if self.text_html:
            content_parts.append(self.text_html)
        
        content = "".join(content_parts) or render_description_html(self.title)

        return {
            "account": (
                "Jugendfeuerwehr"
                if self.target == TargetChoice.JSON_API_JUGEND
                else "Feuerwehr Karlshuld"
            ),
            "disablePushNotifications": not self.heimat_info_push,
            "title": self.title,
            "content": content,
            "status": "Published",
            "type": "Event",
            "startDate": format_iso_utc(self.start_at, millis=True),
            "endDate": None if self.all_day else format_iso_utc(self.end_at, millis=True),
            "location": self.location,
            "externalId": self.google_event_id,
            "image_attachment": self.image_filename or (self.image_url if self.image_url else None),
        }

def build_payload(appointment: Appointment, target: str) -> SyncPayload:
    profile = appointment.profile
    tags = tuple(sorted(profile.django_cms_tags)) if profile else ()
    pool = tuple(sorted(profile.django_cms_pool)) if profile else ()
    
    resolved_title = appointment.resolved_title
    resolved_start = appointment.resolved_start_at
    resolved_end = appointment.resolved_end_at

    image_file = appointment.resolved_image_file
    image_file_path = ""
    image_filename = ""
    if image_file:
        try:
            image_file_path = image_file.path
            image_filename = os.path.basename(image_file.name)
        except Exception:
            image_file_path = ""
            image_filename = os.path.basename(getattr(image_file, "name", "") or "")
    
    return SyncPayload(
        target=target,
        google_event_id=appointment.google_event_id,
        title=resolved_title,
        start_at=resolved_start,
        end_at=resolved_end,
        all_day=appointment.resolved_all_day,
        location=appointment.resolved_location,
        subtitle=appointment.resolved_subtitle,
        text_html=render_description_html(appointment.resolved_text),
        slug=build_django_cms_slug(resolved_title, resolved_start, appointment.resolved_all_day),
        django_cms_tags=tags,
        django_cms_pool=pool,
        django_cms_filer_id=appointment.resolved_django_cms_filer_id,
        image_text=appointment.resolved_image_text,
        image_sha256=appointment.resolved_image_sha256,
        image_url=appointment.resolved_image_url,
        image_file_path=image_file_path,
        image_filename=image_filename,
        heimat_info_push=appointment.resolved_heimat_info_push,
    )
