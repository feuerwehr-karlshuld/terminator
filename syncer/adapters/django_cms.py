"""Adapter for www.feuerwehr-karlshuld.de (Django CMS / Django Admin)."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from django.conf import settings
from django.utils import timezone

from syncer.hashing import SyncPayload
from syncer.models import AuthStatus, TargetChoice
from syncer.redaction import redact_text

from .base import (
    AuthCheckResult,
    LoginResult,
    RemoteCheckResult,
    SyncResult,
    TargetAdapter,
)

_CHANGE_ID_RE = re.compile(r"/admin/termine/termin/(\d+)/change/")
_CAPTCHA_HINTS = ("captcha", "recaptcha", "hcaptcha", "turnstile", "one-time password", "2fa")


def _serialize_cookies(jar: httpx.Cookies) -> list[dict[str, Any]]:
    cookies: list[dict[str, Any]] = []
    for cookie in jar.jar:
        cookies.append(
            {
                "name": cookie.name,
                "value": cookie.value,
                "domain": cookie.domain,
                "path": cookie.path or "/",
                "secure": bool(cookie.secure),
            }
        )
    return cookies


def _load_cookies(auth_state: dict[str, Any]) -> httpx.Cookies:
    jar = httpx.Cookies()
    for item in auth_state.get("cookies", []):
        if not isinstance(item, dict) or not item.get("name"):
            continue
        jar.set(
            name=item["name"],
            value=item.get("value", ""),
            domain=item.get("domain") or "",
            path=item.get("path") or "/",
        )
    return jar


def _is_login_redirect(resp: httpx.Response) -> bool:
    if resp.status_code in (301, 302, 303, 307, 308):
        loc = resp.headers.get("location", "")
        return "/admin/login" in loc or "/login" in loc
    return False


def _has_password_input(html: str) -> bool:
    soup = BeautifulSoup(html, "html.parser")
    return soup.find("input", {"type": "password"}) is not None


def _extract_admin_errors(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    msgs: list[str] = []
    for selector in (".errornote", ".errorlist li"):
        for el in soup.select(selector):
            text = " ".join(el.get_text(" ", strip=True).split())
            if text and text not in msgs:
                msgs.append(text)
    return "; ".join(msgs)


def _has_captcha_or_mfa(html: str) -> bool:
    lowered = html.lower()
    return any(hint in lowered for hint in _CAPTCHA_HINTS)


def _extract_form_data(html: str, form_id: str = "termin_form") -> list[tuple[str, str]]:
    """Parse existing HTML form fields to preserve hidden/default/inline formset fields."""
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form", id=form_id)
    if form is None:
        form = soup.find("form", method=re.compile(r"^post$", re.I))
    if form is None:
        return []

    pairs: list[tuple[str, str]] = []
    for el in form.find_all(["input", "textarea", "select"]):
        name = el.get("name")
        if not name or el.has_attr("disabled"):
            continue
        tag = el.name.lower()
        if tag == "input":
            itype = (el.get("type") or "text").lower()
            if itype in ("submit", "button", "image", "reset", "file"):
                continue
            if itype in ("checkbox", "radio"):
                if el.has_attr("checked"):
                    pairs.append((name, el.get("value", "on")))
                continue
            pairs.append((name, el.get("value", "")))
        elif tag == "textarea":
            pairs.append((name, el.get_text()))
        elif tag == "select":
            selected = el.find_all("option", selected=True)
            if selected:
                for opt in selected:
                    pairs.append((name, opt.get("value", "")))
            elif not el.has_attr("multiple"):
                first = el.find("option")
                if first is not None:
                    pairs.append((name, first.get("value", "")))
    return pairs


def _apply_overrides(
    base_pairs: list[tuple[str, str]],
    overrides: dict[str, str | list[str] | None],
) -> list[tuple[str, str]]:
    """Replace keys present in overrides while preserving all other fields."""
    override_keys = set(overrides.keys())
    result = [(k, v) for k, v in base_pairs if k not in override_keys]
    for key, val in overrides.items():
        if val is None:
            continue
        if isinstance(val, list):
            for item in val:
                result.append((key, str(item)))
        else:
            result.append((key, str(val)))
    return result


class DjangoCmsAdapter(TargetAdapter):
    target = TargetChoice.DJANGO_CMS

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout: int | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url or settings.TARGET_DJANGO_CMS_BASE_URL).rstrip("/")
        self.timeout = timeout if timeout is not None else settings.HTTP_TIMEOUT_SECONDS
        self.transport = transport

    def _origin(self) -> str:
        parsed = urlparse(self.base_url)
        return f"{parsed.scheme}://{parsed.netloc}"

    def _make_client(self, auth_state: dict[str, Any] | None = None) -> httpx.Client:
        cookies = _load_cookies(auth_state) if auth_state else httpx.Cookies()
        return httpx.Client(
            base_url=self.base_url,
            cookies=cookies,
            timeout=self.timeout,
            follow_redirects=False,
            transport=self.transport,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Origin": self._origin(),
            },
        )

    def _payload_overrides(self, payload: SyncPayload) -> dict[str, str | list[str] | None]:
        local_start = timezone.localtime(payload.start_at)
        local_end = timezone.localtime(payload.end_at) if payload.end_at else None

        overrides: dict[str, str | list[str] | None] = {
            "titel": payload.title[:255],
            "slug": payload.slug[:255],
            "start_0": local_start.strftime("%d.%m.%Y"),
            "start_1": "00:00:00" if payload.all_day else local_start.strftime("%H:%M:%S"),
            "end_0": (
                local_end.strftime("%d.%m.%Y")
                if (local_end is not None and not payload.all_day)
                else ""
            ),
            "end_1": (
                local_end.strftime("%H:%M:%S")
                if (local_end is not None and not payload.all_day)
                else ""
            ),
            "ganztaegig": "on" if payload.all_day else None,
            "description_text": payload.subtitle,
            "body_text": payload.text_html,
            "bezeichnung_adresse": payload.location,
        }
        if payload.django_cms_filer_id:
            overrides["image"] = payload.django_cms_filer_id
            overrides["image_text"] = payload.image_text
        if payload.django_cms_tags:
            overrides["tags"] = list(payload.django_cms_tags)
        if payload.django_cms_pool:
            overrides["pool"] = list(payload.django_cms_pool)
        return overrides

    def login(self, username: str, password: str) -> LoginResult:
        if not self.base_url:
            return LoginResult(ok=False, error="TARGET_DJANGO_CMS_BASE_URL is not configured.")
        login_path = "/admin/login/?next=/admin/"
        try:
            with self._make_client() as client:
                get_resp = client.get(login_path)
                if get_resp.status_code != 200:
                    return LoginResult(
                        ok=False,
                        error=f"Unexpected status {get_resp.status_code} loading login page.",
                    )
                if _has_captcha_or_mfa(get_resp.text):
                    return LoginResult(
                        ok=False,
                        error="Login page appears to require CAPTCHA or MFA; cannot sign in automatically.",
                    )

                soup = BeautifulSoup(get_resp.text, "html.parser")
                form = soup.find("form")
                csrf_input = form.find("input", {"name": "csrfmiddlewaretoken"}) if form else None
                if csrf_input is None or not csrf_input.get("value"):
                    return LoginResult(
                        ok=False, error="Could not find csrfmiddlewaretoken on login page."
                    )
                action = (form.get("action") if form else "") or login_path
                next_input = form.find("input", {"name": "next"}) if form else None
                next_val = next_input.get("value", "/admin/") if next_input else "/admin/"

                post_resp = client.post(
                    action,
                    data={
                        "csrfmiddlewaretoken": csrf_input["value"],
                        "username": username,
                        "password": password,
                        "next": next_val,
                    },
                    headers={
                        "Referer": urljoin(self.base_url + "/", login_path.lstrip("/")),
                        "Origin": self._origin(),
                    },
                )

                if post_resp.status_code in (301, 302, 303):
                    loc = post_resp.headers.get("location", "")
                    if "/admin/login" in loc:
                        return LoginResult(ok=False, error="Login redirected back to login page.")
                    auth_state = {"cookies": _serialize_cookies(client.cookies)}
                elif post_resp.status_code == 200:
                    if _has_captcha_or_mfa(post_resp.text):
                        return LoginResult(
                            ok=False,
                            error="Target requested CAPTCHA or MFA challenge.",
                        )
                    err = _extract_admin_errors(post_resp.text) or "Invalid username or password."
                    return LoginResult(
                        ok=False,
                        error=redact_text(err, extra_secrets=(password,)),
                    )
                else:
                    return LoginResult(
                        ok=False,
                        error=f"Unexpected status {post_resp.status_code} during login.",
                    )
        except httpx.HTTPError as exc:
            return LoginResult(
                ok=False, error=f"Network error during login: {redact_text(str(exc), extra_secrets=(password,))}"
            )

        check = self.check_auth(auth_state)
        if not check.is_connected:
            return LoginResult(
                ok=False, error=check.error or "Login appeared to succeed, but session check failed."
            )
        return LoginResult(ok=True, auth_state=auth_state, account_label=username[:160])

    def check_auth(self, auth_state: dict[str, Any]) -> AuthCheckResult:
        if not auth_state or not auth_state.get("cookies"):
            return AuthCheckResult(status=AuthStatus.NOT_SIGNED_IN)
        try:
            with self._make_client(auth_state) as client:
                resp = client.get("/admin/")
                if _is_login_redirect(resp) or resp.status_code in (401, 403):
                    return AuthCheckResult(
                        status=AuthStatus.EXPIRED, error="Session expired. Please sign in again."
                    )
                if resp.status_code == 200 and _has_password_input(resp.text):
                    return AuthCheckResult(
                        status=AuthStatus.EXPIRED, error="Session expired. Please sign in again."
                    )
                if resp.status_code == 200:
                    return AuthCheckResult(status=AuthStatus.CONNECTED)
                return AuthCheckResult(
                    status=AuthStatus.ERROR,
                    error=f"Unexpected HTTP {resp.status_code} checking admin session.",
                )
        except httpx.HTTPError as exc:
            return AuthCheckResult(
                status=AuthStatus.ERROR, error=f"Network error checking session: {exc}"
            )

    def create(self, auth_state: dict[str, Any], payload: SyncPayload) -> SyncResult:
        add_path = "/admin/termine/termin/add/"
        try:
            with self._make_client(auth_state) as client:
                get_resp = client.get(add_path)
                if _is_login_redirect(get_resp) or get_resp.status_code in (401, 403):
                    return SyncResult(
                        ok=False, auth_expired=True, error="Session expired. Please sign in again."
                    )
                if get_resp.status_code == 200 and _has_password_input(get_resp.text):
                    return SyncResult(
                        ok=False, auth_expired=True, error="Session expired. Please sign in again."
                    )
                if get_resp.status_code != 200:
                    return SyncResult(
                        ok=False,
                        error=f"Failed to load add form (HTTP {get_resp.status_code}).",
                        response_excerpt=redact_text(get_resp.text),
                    )

                base_pairs = _extract_form_data(get_resp.text)
                if not any(k == "csrfmiddlewaretoken" and v for k, v in base_pairs):
                    return SyncResult(
                        ok=False, error="Could not find csrfmiddlewaretoken on add form."
                    )

                overrides = self._payload_overrides(payload)
                overrides["_continue"] = "1"
                form_data = _apply_overrides(base_pairs, overrides)

                post_resp = client.post(
                    add_path,
                    content=urlencode(form_data).encode("utf-8"),
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Referer": urljoin(self.base_url + "/", add_path.lstrip("/")),
                        "Origin": self._origin(),
                    },
                )
                if _is_login_redirect(post_resp) or post_resp.status_code in (401, 403):
                    return SyncResult(
                        ok=False, auth_expired=True, error="Session expired. Please sign in again."
                    )
                if post_resp.status_code in (301, 302, 303):
                    loc = post_resp.headers.get("location", "")
                    match = _CHANGE_ID_RE.search(loc)
                    if not match:
                        return SyncResult(
                            ok=False,
                            error=f"Created appointment, but could not parse remote ID from redirect: {loc}",
                            response_excerpt=redact_text(loc),
                        )
                    return SyncResult(ok=True, remote_id=match.group(1))
                if post_resp.status_code == 200:
                    err = _extract_admin_errors(post_resp.text) or "Validation failed on target form."
                    return SyncResult(
                        ok=False,
                        error=redact_text(err),
                        response_excerpt=redact_text(err),
                    )
                return SyncResult(
                    ok=False,
                    error=f"Unexpected HTTP {post_resp.status_code} creating appointment.",
                    response_excerpt=redact_text(post_resp.text),
                )
        except httpx.HTTPError as exc:
            return SyncResult(ok=False, error=f"Network error creating appointment: {exc}")

    def update(
        self, auth_state: dict[str, Any], remote_id: str, payload: SyncPayload
    ) -> SyncResult:
        change_path = f"/admin/termine/termin/{remote_id}/change/"
        try:
            with self._make_client(auth_state) as client:
                get_resp = client.get(change_path)
                if _is_login_redirect(get_resp) or get_resp.status_code in (401, 403):
                    return SyncResult(
                        ok=False, auth_expired=True, error="Session expired. Please sign in again."
                    )
                if get_resp.status_code == 200 and _has_password_input(get_resp.text):
                    return SyncResult(
                        ok=False, auth_expired=True, error="Session expired. Please sign in again."
                    )
                if get_resp.status_code == 404:
                    return SyncResult(
                        ok=False,
                        not_found=True,
                        error=f"Remote appointment {remote_id} not found on target.",
                    )
                if get_resp.status_code != 200:
                    return SyncResult(
                        ok=False,
                        error=f"Failed to load edit form (HTTP {get_resp.status_code}).",
                        response_excerpt=redact_text(get_resp.text),
                    )

                base_pairs = _extract_form_data(get_resp.text)
                if not any(k == "csrfmiddlewaretoken" and v for k, v in base_pairs):
                    return SyncResult(
                        ok=False, error="Could not find csrfmiddlewaretoken on edit form."
                    )

                overrides = self._payload_overrides(payload)
                overrides["_save"] = "Sichern"
                form_data = _apply_overrides(base_pairs, overrides)

                post_resp = client.post(
                    change_path,
                    content=urlencode(form_data).encode("utf-8"),
                    headers={
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Referer": urljoin(self.base_url + "/", change_path.lstrip("/")),
                        "Origin": self._origin(),
                    },
                )
                if _is_login_redirect(post_resp) or post_resp.status_code in (401, 403):
                    return SyncResult(
                        ok=False, auth_expired=True, error="Session expired. Please sign in again."
                    )
                if post_resp.status_code in (301, 302, 303):
                    return SyncResult(ok=True, remote_id=remote_id)
                if post_resp.status_code == 200:
                    err = _extract_admin_errors(post_resp.text) or "Validation failed on target form."
                    return SyncResult(
                        ok=False,
                        error=redact_text(err),
                        response_excerpt=redact_text(err),
                    )
                return SyncResult(
                    ok=False,
                    error=f"Unexpected HTTP {post_resp.status_code} updating appointment.",
                    response_excerpt=redact_text(post_resp.text),
                )
        except httpx.HTTPError as exc:
            return SyncResult(ok=False, error=f"Network error updating appointment: {exc}")

    def delete(self, auth_state: dict[str, Any], remote_id: str) -> SyncResult:
        del_path = f"/admin/termine/termin/{remote_id}/delete/"
        try:
            with self._make_client(auth_state) as client:
                get_resp = client.get(del_path)
                if _is_login_redirect(get_resp) or get_resp.status_code in (401, 403):
                    return SyncResult(
                        ok=False, auth_expired=True, error="Session expired. Please sign in again."
                    )
                if get_resp.status_code == 404:
                    return SyncResult(ok=True, remote_id="")
                if get_resp.status_code != 200:
                    return SyncResult(
                        ok=False,
                        error=f"Failed to load delete confirmation (HTTP {get_resp.status_code}).",
                        response_excerpt=redact_text(get_resp.text),
                    )

                soup = BeautifulSoup(get_resp.text, "html.parser")
                if soup.find("input", {"type": "password"}) is not None:
                    return SyncResult(
                        ok=False, auth_expired=True, error="Session expired. Please sign in again."
                    )
                csrf_input = soup.find("input", {"name": "csrfmiddlewaretoken"})
                if csrf_input is None or not csrf_input.get("value"):
                    return SyncResult(
                        ok=False, error="Could not find csrfmiddlewaretoken on delete page."
                    )

                post_resp = client.post(
                    del_path,
                    data={"csrfmiddlewaretoken": csrf_input["value"], "post": "yes"},
                    headers={
                        "Referer": urljoin(self.base_url + "/", del_path.lstrip("/")),
                        "Origin": self._origin(),
                    },
                )
                if _is_login_redirect(post_resp) or post_resp.status_code in (401, 403):
                    return SyncResult(
                        ok=False, auth_expired=True, error="Session expired. Please sign in again."
                    )
                if post_resp.status_code in (301, 302, 303):
                    return SyncResult(ok=True, remote_id="")
                return SyncResult(
                    ok=False,
                    error=f"Unexpected HTTP {post_resp.status_code} deleting appointment.",
                    response_excerpt=redact_text(post_resp.text),
                )
        except httpx.HTTPError as exc:
            return SyncResult(ok=False, error=f"Network error deleting appointment: {exc}")

    def verify_remote(
        self, auth_state: dict[str, Any], remote_id: str
    ) -> RemoteCheckResult:
        change_path = f"/admin/termine/termin/{remote_id}/change/"
        try:
            with self._make_client(auth_state) as client:
                resp = client.get(change_path)
                if _is_login_redirect(resp) or resp.status_code in (401, 403):
                    return RemoteCheckResult(
                        exists=None, auth_expired=True, error="Session expired."
                    )
                if resp.status_code == 200 and _has_password_input(resp.text):
                    return RemoteCheckResult(
                        exists=None, auth_expired=True, error="Session expired."
                    )
                if resp.status_code == 200:
                    return RemoteCheckResult(exists=True)
                if resp.status_code in (301, 302, 303, 404):
                    return RemoteCheckResult(exists=False)
                return RemoteCheckResult(
                    exists=None, error=f"Unexpected HTTP {resp.status_code}."
                )
        except httpx.HTTPError as exc:
            return RemoteCheckResult(exists=None, error=f"Network error: {exc}")
