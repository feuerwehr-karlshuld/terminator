"""Adapter for www.heimat-info.de (Azure REST/JSON API with JWT auth)."""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any
from urllib.parse import quote

import httpx
from django.conf import settings
from django.utils import timezone

from syncer.hashing import SyncPayload, format_iso_utc, render_description_html
from syncer.models import AuthStatus, TargetChoice
from syncer.redaction import redact_text

from .base import (
    AuthCheckResult,
    LoginResult,
    RemoteCheckResult,
    SyncResult,
    TargetAdapter,
)


def _decode_jwt_exp(token: str) -> datetime | None:
    """Decode only the JWT `exp` claim (no signature verification needed client-side)."""
    parts = (token or "").split(".")
    if len(parts) != 3:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        exp = payload.get("exp")
        if isinstance(exp, (int, float)):
            return datetime.fromtimestamp(exp, tz=dt_timezone.utc)
    except Exception:
        return None
    return None


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


class JsonApiAdapter(TargetAdapter):
    target = TargetChoice.JSON_API

    def __init__(
        self,
        *,
        target: str = TargetChoice.JSON_API,
        base_url: str | None = None,
        origin: str | None = None,
        caller_version: str | None = None,
        organization_id: str | None = None,
        disable_push: bool | None = None,
        send_to_newspaper: bool | None = None,
        refresh_path: str | None = None,
        timeout: int | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.target = target
        self.base_url = (base_url or settings.TARGET_JSON_API_BASE_URL).rstrip("/")
        self.origin = (origin or settings.TARGET_JSON_API_ORIGIN).rstrip("/")
        self.caller_version = (
            caller_version
            if caller_version is not None
            else settings.TARGET_JSON_API_CALLER_VERSION
        )
        default_org_id = (
            settings.TARGET_JSON_API_JUGEND_ORGANIZATION_ID
            if target == TargetChoice.JSON_API_JUGEND
            else settings.TARGET_JSON_API_ORGANIZATION_ID
        )
        self.configured_org_id = (
            organization_id if organization_id is not None else default_org_id
        )
        self._disable_push_override = disable_push
        self.disable_push = (
            disable_push if disable_push is not None else settings.TARGET_JSON_API_DISABLE_PUSH
        )
        self.send_to_newspaper = (
            send_to_newspaper
            if send_to_newspaper is not None
            else settings.TARGET_JSON_API_SEND_TO_NEWSPAPER
        )
        self.refresh_path = (
            refresh_path
            if refresh_path is not None
            else settings.TARGET_JSON_API_REFRESH_PATH
        ).strip()
        self.timeout = timeout if timeout is not None else settings.HTTP_TIMEOUT_SECONDS
        self.transport = transport

    def _headers(self, access_token: str = "") -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Origin": self.origin,
            "Referer": f"{self.origin}/",
            "calleros": "",
            "callertype": "web",
            "callerversion": self.caller_version,
        }
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        return headers

    def _make_client(self, access_token: str = "") -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            transport=self.transport,
            headers=self._headers(access_token),
        )

    def _query_flags(self, payload: SyncPayload | None = None) -> dict[str, str]:
        if self._disable_push_override is not None:
            disable_push = self._disable_push_override
        elif payload is not None:
            disable_push = not payload.heimat_info_push
        else:
            disable_push = self.disable_push
        return {
            "sendToNewspaperResponsible": "true" if self.send_to_newspaper else "false",
            "disablePushNotifications": "true" if disable_push else "false",
        }

    def _event_fields(self, payload: SyncPayload, org_id: str) -> dict[str, Any]:
        import html
        content_parts = []
        if payload.subtitle:
            content_parts.append(f"<p><strong>{html.escape(payload.subtitle)}</strong></p>")
        if payload.text_html:
            content_parts.append(payload.text_html)
        content = "".join(content_parts) or render_description_html(payload.title)

        return {
            "organizationId": org_id,
            "title": payload.title,
            "content": content,
            "status": "Published",
            "type": "Event",
            "startDate": format_iso_utc(payload.start_at, millis=True),
            "endDate": None if payload.all_day else format_iso_utc(payload.end_at, millis=True),
            "location": payload.location,
            "externalId": payload.google_event_id,
        }

    def _upload_image_attachment(
        self,
        client: httpx.Client,
        post_id: str,
        payload: SyncPayload,
        access_token: str,
    ) -> SyncResult | None:
        """Upload local image to /files/ and link via /attachments/. Returns SyncResult on error, else None."""
        if not payload.image_file_path or not os.path.isfile(payload.image_file_path):
            return None
        filename = payload.image_filename or os.path.basename(payload.image_file_path)
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        with open(payload.image_file_path, "rb") as fh:
            file_bytes = fh.read()

        file_resp = client.post(
            "/files/",
            files={"file": (filename, file_bytes, content_type)},
        )
        if file_resp.status_code in (401, 403):
            return SyncResult(
                ok=False, remote_id=post_id, auth_expired=True, error="Token expired or unauthorized."
            )
        if file_resp.status_code != 200:
            return SyncResult(
                ok=False,
                remote_id=post_id,
                error=f"Failed to upload image file (HTTP {file_resp.status_code}).",
                response_excerpt=redact_text(file_resp.text, extra_secrets=(access_token,)),
            )

        blob_url = file_resp.text.strip().strip('"')
        if not blob_url.startswith("http"):
            return SyncResult(
                ok=False,
                remote_id=post_id,
                error="Image upload did not return a valid blob URL.",
                response_excerpt=redact_text(file_resp.text, extra_secrets=(access_token,)),
            )

        att_resp = client.post(
            "/attachments/",
            json={
                "id": "00000000-0000-0000-0000-000000000000",
                "type": "Picture",
                "parentObjectId": post_id,
                "url": blob_url,
                "filename": filename,
            },
        )
        if att_resp.status_code in (401, 403):
            return SyncResult(
                ok=False, remote_id=post_id, auth_expired=True, error="Token expired or unauthorized."
            )
        if att_resp.status_code not in (200, 201):
            return SyncResult(
                ok=False,
                remote_id=post_id,
                error=f"Failed to attach uploaded image (HTTP {att_resp.status_code}).",
                response_excerpt=redact_text(att_resp.text, extra_secrets=(access_token,)),
            )
        return None

    def login(self, username: str, password: str) -> LoginResult:
        if not self.base_url:
            return LoginResult(ok=False, error="TARGET_JSON_API_BASE_URL is not configured.")
        try:
            with self._make_client() as client:
                resp = client.post(
                    "/appuserauthentication/login",
                    json={"emailaddress": username, "password": password},
                )
        except httpx.HTTPError as exc:
            return LoginResult(
                ok=False,
                error=f"Network error during login: {redact_text(str(exc), extra_secrets=(password,))}",
            )

        if resp.status_code in (400, 401, 403):
            return LoginResult(ok=False, error="Invalid email address or password.")
        if resp.status_code != 200:
            return LoginResult(
                ok=False,
                error=f"Unexpected HTTP {resp.status_code} during login.",
            )

        try:
            data = resp.json()
        except ValueError:
            return LoginResult(ok=False, error="Login response was not valid JSON.")

        if data.get("type") != "Success" or not data.get("accessToken"):
            return LoginResult(
                ok=False, error=f"Login failed (response type: {data.get('type', 'unknown')})."
            )

        org_ids = data.get("organizationIds") or []
        org_id = (
            self.configured_org_id
            or data.get("favoriteOrganizationId")
            or (org_ids[0] if org_ids else "")
        )
        if not org_id:
            return LoginResult(
                ok=False,
                error="Login succeeded, but account has no organizationId assigned.",
            )

        access_token = data["accessToken"]
        refresh_token = data.get("refreshToken", "")
        token_exp = _decode_jwt_exp(access_token)
        refresh_exp = _parse_iso_utc(data.get("refreshTokenValidUntil"))

        auth_state = {
            "accessToken": access_token,
            "refreshToken": refresh_token,
            "refreshTokenValidUntil": data.get("refreshTokenValidUntil"),
            "userId": data.get("userId", ""),
            "organizationId": org_id,
        }

        check = self.check_auth(auth_state)
        if not check.is_connected:
            return LoginResult(
                ok=False,
                error=check.error or "Login returned a token, but verification request failed.",
            )

        return LoginResult(
            ok=True,
            auth_state=auth_state,
            account_label=username[:160],
            token_expires_at=token_exp,
            refresh_expires_at=refresh_exp,
        )

    def refresh_auth(self, auth_state: dict[str, Any]) -> LoginResult | None:
        """Refresh an expired accessToken using the stored refreshToken when TARGET_JSON_API_REFRESH_PATH is configured."""
        if not self.refresh_path:
            return None
        refresh_token = (auth_state or {}).get("refreshToken", "")
        if not refresh_token:
            return LoginResult(ok=False, error="No refresh token available.")
        refresh_exp = _parse_iso_utc(auth_state.get("refreshTokenValidUntil"))
        if refresh_exp is not None and refresh_exp <= timezone.now():
            return LoginResult(ok=False, error="Refresh token expired; sign in again.")

        uses_path_token = "{refresh_token}" in self.refresh_path
        raw_path = (
            self.refresh_path.replace("{refresh_token}", quote(refresh_token, safe=""))
            if uses_path_token
            else self.refresh_path
        )
        path = raw_path if raw_path.startswith("/") else f"/{raw_path}"
        try:
            with self._make_client() as client:
                if uses_path_token:
                    resp = client.post(path)
                else:
                    resp = client.post(
                        path,
                        json={
                            "refreshToken": refresh_token,
                            "accessToken": auth_state.get("accessToken", ""),
                        },
                    )
        except httpx.HTTPError as exc:
            return LoginResult(
                ok=False,
                error=f"Network error refreshing token: {redact_text(str(exc), extra_secrets=(refresh_token,))}",
            )

        if resp.status_code in (401, 403):
            return LoginResult(
                ok=False,
                error="Refresh token rejected (HTTP 401/403); sign in again.",
            )
        if resp.status_code >= 400:
            return LoginResult(
                ok=False,
                error=f"Token refresh failed (HTTP {resp.status_code}): {redact_text(resp.text[:300], extra_secrets=(refresh_token,))}",
            )
        try:
            data = resp.json()
        except ValueError:
            return LoginResult(ok=False, error="Token refresh returned invalid JSON.")

        if "type" in data and data.get("type") != "Success":
            return LoginResult(
                ok=False,
                error=f"Token refresh failed (response type: {data.get('type', 'unknown')}).",
            )

        new_access = data.get("accessToken", "")
        if not new_access:
            return LoginResult(ok=False, error="Token refresh succeeded but returned no accessToken.")
        new_refresh = data.get("refreshToken") or refresh_token
        new_refresh_valid_until = (
            data.get("refreshTokenValidUntil") or auth_state.get("refreshTokenValidUntil")
        )
        token_exp = _decode_jwt_exp(new_access)
        new_refresh_exp = _parse_iso_utc(new_refresh_valid_until)
        new_state = {
            **auth_state,
            "accessToken": new_access,
            "refreshToken": new_refresh,
            "refreshTokenValidUntil": new_refresh_valid_until,
        }
        return LoginResult(
            ok=True,
            auth_state=new_state,
            token_expires_at=token_exp,
            refresh_expires_at=new_refresh_exp,
        )

    def check_auth(self, auth_state: dict[str, Any]) -> AuthCheckResult:
        access_token = (auth_state or {}).get("accessToken", "")
        user_id = (auth_state or {}).get("userId", "")
        if not access_token:
            return AuthCheckResult(status=AuthStatus.NOT_SIGNED_IN)

        token_exp = _decode_jwt_exp(access_token)
        refresh_exp = _parse_iso_utc(auth_state.get("refreshTokenValidUntil"))
        now = timezone.now()

        if token_exp is not None and token_exp <= now + timedelta(seconds=60):
            return AuthCheckResult(
                status=AuthStatus.EXPIRED,
                error="Access token expired (~30m TTL). Please sign in again on Connections.",
                token_expires_at=token_exp,
                refresh_expires_at=refresh_exp,
            )

        probe_path = (
            f"/appusers/{user_id}/organizations"
            if user_id
            else f"/organizations/{auth_state.get('organizationId', '')}"
        )
        try:
            with self._make_client(access_token) as client:
                resp = client.get(probe_path)
                if resp.status_code in (401, 403):
                    return AuthCheckResult(
                        status=AuthStatus.EXPIRED,
                        error="Token rejected by API (HTTP 401/403). Please sign in again.",
                        token_expires_at=token_exp,
                        refresh_expires_at=refresh_exp,
                    )
                if resp.status_code == 200:
                    return AuthCheckResult(
                        status=AuthStatus.CONNECTED,
                        token_expires_at=token_exp,
                        refresh_expires_at=refresh_exp,
                    )
                return AuthCheckResult(
                    status=AuthStatus.ERROR,
                    error=f"Unexpected HTTP {resp.status_code} verifying API session.",
                    token_expires_at=token_exp,
                    refresh_expires_at=refresh_exp,
                )
        except httpx.HTTPError as exc:
            return AuthCheckResult(
                status=AuthStatus.ERROR,
                error=f"Network error verifying API session: {exc}",
                token_expires_at=token_exp,
                refresh_expires_at=refresh_exp,
            )

    def create(self, auth_state: dict[str, Any], payload: SyncPayload) -> SyncResult:
        access_token = auth_state.get("accessToken", "")
        org_id = auth_state.get("organizationId", "")
        if not access_token or not org_id:
            return SyncResult(ok=False, auth_expired=True, error="Not signed in.")

        new_id = str(uuid.uuid4())
        body = {
            "id": new_id,
            **self._event_fields(payload, org_id),
            "contentPreview": "",
            "attachments": [],
            "createdOn": None,
            "visibleUntil": None,
        }
        try:
            with self._make_client(access_token) as client:
                resp = client.post("/posts/", params=self._query_flags(payload), json=body)
                if resp.status_code in (401, 403):
                    return SyncResult(
                        ok=False, auth_expired=True, error="Token expired or unauthorized."
                    )
                if resp.status_code not in (200, 201):
                    return SyncResult(
                        ok=False,
                        error=f"Failed to create event (HTTP {resp.status_code}).",
                        response_excerpt=redact_text(resp.text, extra_secrets=(access_token,)),
                    )
                try:
                    created = resp.json()
                    remote_id = str(created.get("id") or new_id)
                except ValueError:
                    remote_id = new_id

                if payload.image_file_path:
                    err_res = self._upload_image_attachment(
                        client, remote_id, payload, access_token
                    )
                    if err_res is not None:
                        return err_res
        except httpx.HTTPError as exc:
            return SyncResult(ok=False, error=f"Network error creating event: {exc}")

        return SyncResult(ok=True, remote_id=remote_id)

    def update(
        self, auth_state: dict[str, Any], remote_id: str, payload: SyncPayload
    ) -> SyncResult:
        access_token = auth_state.get("accessToken", "")
        org_id = auth_state.get("organizationId", "")
        if not access_token or not org_id:
            return SyncResult(ok=False, auth_expired=True, error="Not signed in.")

        try:
            with self._make_client(access_token) as client:
                get_resp = client.get(f"/posts/{remote_id}")
                if get_resp.status_code in (401, 403):
                    return SyncResult(
                        ok=False, auth_expired=True, error="Token expired or unauthorized."
                    )
                if get_resp.status_code == 404:
                    return SyncResult(
                        ok=False,
                        not_found=True,
                        error=f"Remote event {remote_id} not found on target.",
                    )
                if get_resp.status_code != 200:
                    return SyncResult(
                        ok=False,
                        error=f"Failed to load existing event (HTTP {get_resp.status_code}).",
                        response_excerpt=redact_text(get_resp.text, extra_secrets=(access_token,)),
                    )

                existing = get_resp.json()
                existing_attachments = existing.get("attachments") or []
                has_image = bool(
                    payload.image_file_path and os.path.isfile(payload.image_file_path)
                )
                image_already_attached = has_image and any(
                    isinstance(att, dict) and att.get("filename") == payload.image_filename
                    for att in existing_attachments
                )

                # Preserve attachments if no image is managed by terminator or if unchanged
                body = dict(existing)
                body.update(self._event_fields(payload, org_id))
                body["id"] = remote_id
                if has_image and not image_already_attached:
                    body["attachments"] = []

                put_resp = client.put("/posts/", params=self._query_flags(payload), json=body)
                if put_resp.status_code in (401, 403):
                    return SyncResult(
                        ok=False, auth_expired=True, error="Token expired or unauthorized."
                    )
                if put_resp.status_code not in (200, 204):
                    return SyncResult(
                        ok=False,
                        error=f"Failed to update event (HTTP {put_resp.status_code}).",
                        response_excerpt=redact_text(put_resp.text, extra_secrets=(access_token,)),
                    )

                if has_image and not image_already_attached:
                    for att in existing_attachments:
                        att_id = att.get("id") if isinstance(att, dict) else None
                        if att_id:
                            client.delete(f"/attachments/{att_id}")
                    err_res = self._upload_image_attachment(
                        client, remote_id, payload, access_token
                    )
                    if err_res is not None:
                        return err_res
        except httpx.HTTPError as exc:
            return SyncResult(ok=False, error=f"Network error updating event: {exc}")
        except ValueError:
            return SyncResult(ok=False, error="Existing event response was not valid JSON.")

        return SyncResult(ok=True, remote_id=remote_id)

    def delete(self, auth_state: dict[str, Any], remote_id: str) -> SyncResult:
        access_token = auth_state.get("accessToken", "")
        if not access_token:
            return SyncResult(ok=False, auth_expired=True, error="Not signed in.")
        try:
            with self._make_client(access_token) as client:
                resp = client.delete(f"/posts/{remote_id}")
        except httpx.HTTPError as exc:
            return SyncResult(ok=False, error=f"Network error deleting event: {exc}")

        if resp.status_code in (401, 403):
            return SyncResult(
                ok=False, auth_expired=True, error="Token expired or unauthorized."
            )
        if resp.status_code in (200, 204, 404):
            return SyncResult(ok=True, remote_id="")
        return SyncResult(
            ok=False,
            error=f"Failed to delete event (HTTP {resp.status_code}).",
            response_excerpt=redact_text(resp.text, extra_secrets=(access_token,)),
        )

    def verify_remote(
        self, auth_state: dict[str, Any], remote_id: str
    ) -> RemoteCheckResult:
        access_token = auth_state.get("accessToken", "")
        if not access_token:
            return RemoteCheckResult(exists=None, auth_expired=True, error="Not signed in.")
        try:
            with self._make_client(access_token) as client:
                resp = client.get(f"/posts/{remote_id}")
        except httpx.HTTPError as exc:
            return RemoteCheckResult(exists=None, error=f"Network error: {exc}")

        if resp.status_code in (401, 403):
            return RemoteCheckResult(exists=None, auth_expired=True, error="Token expired.")
        if resp.status_code == 200:
            body = resp.text.strip()
            if not body or body == "null":
                return RemoteCheckResult(exists=False)
            return RemoteCheckResult(exists=True)
        if resp.status_code in (204, 404):
            return RemoteCheckResult(exists=False)
        return RemoteCheckResult(exists=None, error=f"Unexpected HTTP {resp.status_code}.")
