"""Image URL parsing, Filer admin scraping, and local caching under MEDIA_ROOT."""
from __future__ import annotations

import hashlib
import os
import re
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from django.conf import settings
from django.core.files.base import ContentFile

from .adapters.django_cms import (
    DjangoCmsAdapter,
    _has_password_input,
    _is_login_redirect,
    _load_cookies,
)
from .crypto import CryptoConfigError, decrypt_auth_state
from .models import Appointment, EventProfile, TargetChoice, TargetSession

_FILER_ID_RE = re.compile(r"/admin/filer/(?:image|file)/(\d+)(?:/|$)")
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def extract_filer_id(url: str) -> str:
    """Extract numeric django-filer ID from a Filer admin URL, if present."""
    match = _FILER_ID_RE.search((url or "").strip())
    return match.group(1) if match else ""


def is_filer_admin_url(url: str) -> bool:
    return bool(_FILER_ID_RE.search((url or "").strip()))


def extract_media_url_from_filer_html(html: str, base_url: str) -> str:
    """Find the original image media URL on a django-filer admin change page."""
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[str] = []

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if "/media/filer_public/" in href and "/filer_public_thumbnails/" not in href:
            candidates.append(href)

    for img in soup.find_all("img", src=True):
        src = img["src"].strip()
        if "/media/filer_public/" in src and "/filer_public_thumbnails/" not in src:
            candidates.append(src)

    # Fallback to thumbnails only if no original filer_public link was found
    if not candidates:
        for img in soup.find_all("img", src=True):
            src = img["src"].strip()
            if "/media/filer_public" in src:
                candidates.append(src)

    if not candidates:
        return ""
    return urljoin(base_url.rstrip("/") + "/", candidates[0].lstrip("/"))


def _safe_filename(url: str, content_type: str) -> str:
    path = urlparse(url).path
    name = os.path.basename(path) or "image"
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    if "." not in name:
        ext = ".png"
        if "jpeg" in content_type or "jpg" in content_type:
            ext = ".jpg"
        elif "webp" in content_type:
            ext = ".webp"
        elif "gif" in content_type:
            ext = ".gif"
        name += ext
    return name[:120]


def _get_django_cms_auth_state() -> tuple[dict | None, str]:
    session = TargetSession.objects.filter(target=TargetChoice.DJANGO_CMS).first()
    if not session or not session.encrypted_auth_state:
        return None, "Feuerwehr Karlshuld is not signed in. Sign in on Connections first."
    try:
        return decrypt_auth_state(session.encrypted_auth_state), ""
    except CryptoConfigError as exc:
        return None, str(exc)


def clear_owner_image(owner: EventProfile | Appointment, *, is_override: bool = False) -> None:
    prefix = "override_" if is_override else ""
    file_field = getattr(owner, f"{prefix}image_file")
    if file_field:
        file_field.delete(save=False)
    setattr(owner, f"{prefix}image_file", "")
    setattr(owner, f"{prefix}image_sha256", "")
    setattr(owner, f"{prefix}image_source_url", "")


def download_image_for_owner(
    owner: EventProfile | Appointment,
    *,
    is_override: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> tuple[bool, str]:
    """
    Download and locally cache the image referenced by `owner` (EventProfile or Appointment).
    Returns (ok, message).
    """
    prefix = "override_" if is_override else ""
    image_url = (getattr(owner, f"{prefix}image_url") or "").strip()
    filer_id = (getattr(owner, f"{prefix}django_cms_filer_id") or "").strip()

    if not image_url and not filer_id:
        clear_owner_image(owner, is_override=is_override)
        owner.save()
        return True, ""

    parsed_id = extract_filer_id(image_url)
    if parsed_id and not filer_id:
        filer_id = parsed_id
        setattr(owner, f"{prefix}django_cms_filer_id", filer_id)

    base_url = settings.TARGET_DJANGO_CMS_BASE_URL.rstrip("/")
    timeout = settings.HTTP_TIMEOUT_SECONDS
    resolved_media_url = ""

    try:
        if image_url and not is_filer_admin_url(image_url):
            # Direct public media URL
            resolved_media_url = image_url
            with httpx.Client(
                timeout=timeout, follow_redirects=True, transport=transport
            ) as client:
                img_resp = client.get(resolved_media_url)
        else:
            # Admin filer URL or bare filer ID: scrape media URL using django_cms session
            auth_state, err = _get_django_cms_auth_state()
            if auth_state is None:
                owner.save()
                return False, (
                    f"Saved Filer ID {filer_id or '?'}, but could not download image yet: {err}"
                )
            admin_path = (
                urlparse(image_url).path
                if image_url
                else f"/admin/filer/image/{filer_id}/change/"
            )
            adapter = DjangoCmsAdapter(base_url=base_url, timeout=timeout, transport=transport)
            with adapter._make_client(auth_state) as client:
                page_resp = client.get(admin_path)
                if _is_login_redirect(page_resp) or page_resp.status_code in (401, 403) or (
                    page_resp.status_code == 200 and _has_password_input(page_resp.text)
                ):
                    owner.save()
                    return False, (
                        f"Saved Filer ID {filer_id or '?'}, but Feuerwehr Karlshuld session expired. "
                        "Sign in on Connections and re-save or click 'Fetch image'."
                    )
                if page_resp.status_code != 200:
                    owner.save()
                    return False, (
                        f"Failed to load Filer admin page (HTTP {page_resp.status_code})."
                    )
                resolved_media_url = extract_media_url_from_filer_html(page_resp.text, base_url)
                if not resolved_media_url:
                    owner.save()
                    return False, (
                        f"Could not find an image URL on the Filer admin page for ID {filer_id}."
                    )
                # Download media file (with cookies if same origin, or plain)
                with httpx.Client(
                    cookies=_load_cookies(auth_state),
                    timeout=timeout,
                    follow_redirects=True,
                    transport=transport,
                ) as dl_client:
                    img_resp = dl_client.get(resolved_media_url)
    except httpx.HTTPError as exc:
        owner.save()
        return False, f"Network error downloading image: {exc}"

    if img_resp.status_code != 200 or not img_resp.content:
        owner.save()
        return False, f"Failed to download image (HTTP {img_resp.status_code})."

    ct = (img_resp.headers.get("content-type") or "").lower()
    ext = os.path.splitext(urlparse(resolved_media_url).path)[1].lower()
    if not ct.startswith("image/") and ext not in _IMAGE_EXTS:
        owner.save()
        return False, f"URL did not return an image (Content-Type: {ct or 'unknown'})."

    content = img_resp.content
    sha256 = hashlib.sha256(content).hexdigest()
    filename = _safe_filename(resolved_media_url, ct)

    old_file = getattr(owner, f"{prefix}image_file")
    if old_file:
        old_file.delete(save=False)

    getattr(owner, f"{prefix}image_file").save(filename, ContentFile(content), save=False)
    setattr(owner, f"{prefix}image_sha256", sha256)
    setattr(owner, f"{prefix}image_source_url", resolved_media_url[:500])
    owner.save()
    return True, f"Downloaded image '{filename}'."
