# Target Integrations & HAR Specification

This document specifies the shared adapter contract and the sanitized HTTP contracts extracted from HAR recordings for both target websites.

> **Privacy note:** No passwords, cookies, CSRF tokens, JWTs, refresh tokens, user IDs, or private record contents from HAR files are stored in this document.

## 1. Shared Adapter Contract

Each target implements a small adapter class encapsulating all site-specific HTTP details:

- `login(username: str, password: str) -> AuthState`
  - Uses credentials **in memory only** (Option A: never persisted or logged).
  - Performs the target's login flow, verifies success via `check_auth()`, and returns the auth state (cookies for `django_cms`, tokens for `json_api`) for `Fernet`-encrypted persistence.
- `check_auth(auth_state) -> AuthStatus`
  - Probes a protected endpoint and confirms the session/token is valid (no redirect to `/login/`, no password form, no `401`/`403`).
- `refresh_auth(auth_state) -> AuthState | None` *(optional)*
  - For token-based targets (`json_api`), silently exchanges a valid `refreshToken` for a new `accessToken` when the short-lived access token expires. Returns `None` if re-login is required.
- `list_existing(auth_state) -> list[RemoteAppointmentSummary]`
  - Lists remote appointments (supports initial linking and duplicate checks).
- `create(appointment, profile, images) -> SyncResult`
  - Creates a new remote entry and returns `remote_id`.
- `update(remote_id, appointment, profile, images) -> SyncResult`
  - Updates an existing remote entry (preserving fields not owned by `terminator`).
- `delete(remote_id) -> SyncResult`
  - Deletes a remote entry (only invoked on explicit user confirmation).
- `verify_remote(auth_state, remote_id) -> RemoteCheckResult`
  - Fetches a `terminator`-created remote entry to confirm existence (without comparing contents); returns `exists=True`, `exists=False`, or `exists=None` with `auth_expired`/`error`.

*Saving on either target publishes immediately; `terminator` therefore calls `create` / `update` / `delete` only on explicit user triggers.*

## 2. Target 1 Spec — `django_cms` (`www.feuerwehr-karlshuld.de`)

Classic server-rendered **Django Admin** (Django CMS + **`django-filer`** + **CKEditor**).

- **Base URL:** `https://www.feuerwehr-karlshuld.de` (`TARGET_DJANGO_CMS_BASE_URL`)
- **Auth mechanism:** Session cookies + Django CSRF token (`csrfmiddlewaretoken` form field + `csrftoken` cookie + matching `Referer`/`Origin` headers).
  *(Note: DevTools sanitized HAR stripped `Cookie`/`Set-Cookie` headers, so exact cookie names will be verified live during the adapter spike.)*
- **Login flow:**
  1. `GET /admin/login/?next=/admin/` (fetch CSRF token + initial cookies)
  2. `POST /admin/login/?next=/admin/` (`application/x-www-form-urlencoded`):
     - `csrfmiddlewaretoken`
     - `username`
     - `password`
     - `next=/admin/`
  3. Expect `302` → `/admin/`.
- **Auth probe:** `GET /admin/` → expect `200` with no login form / password input.
- **Endpoints:**
  - **List:** `GET /admin/termine/termin/` (HTML table)
  - **Create:** `GET /admin/termine/termin/add/` + `POST /admin/termine/termin/add/` (`application/x-www-form-urlencoded`)
  - **Read / Edit form / Existence check:** `GET /admin/termine/termin/<id>/change/` (verified via `open-the-create-new-appointment-without-images.hal`; `200` confirms existence, non-login `302` redirect or `404` indicates missing).
  - **Update:** `POST /admin/termine/termin/<id>/change/`
  - **Delete:** `GET /admin/termine/termin/<id>/delete/` + `POST /admin/termine/termin/<id>/delete/` with `csrfmiddlewaretoken` and `post=yes`
  - **Success detection:** `302` redirect (typically to `/admin/termine/termin/` when submitting `_save=Sichern`). `200 OK` indicates validation failure (`.errorlist` / `.errornote`).
  - **Capturing `remote_id` on create:** Submit with `_continue=1` (instead of `_save`) so Django redirects directly to `/admin/termine/termin/<id>/change/` and exposes the new ID immediately.
- **Form (`#termin_form`) fields:**
  - **Required:**
    - `titel` (text, max 255)
    - `slug` (text, max 255)
    - `start_0` (`DD.MM.YYYY`), `start_1` (`HH:MM:SS`)
  - **Optional scalars:**
    - `end_0` (`DD.MM.YYYY`), `end_1` (`HH:MM:SS`)
    - `ganztaegig` (checkbox)
    - `publish_date_0`, `publish_date_1` (optional publish schedule)
    - `description_text` (textarea — plain summary text)
    - `body_text` (textarea, `CMS_CKEditor` — HTML body)
    - `bezeichnung_adresse` (textarea — venue name / short address field, verified via `update-appointment-with-short-address-field.hal`; `adresse` left empty)
    - `adresse` (textarea — street/city)
    - `lat`, `lng` (number)
    - `deactivate` (checkbox)
  - **Multi-select taxonomy (maps well to `EventProfile`):**
    - `tags` (`selectfilter`): e.g. `4` (`Feuerwehr`), `5` (`Jugend`), `3` (`Verein`)
    - `pool` (`selectfilter`): e.g. `4` (`Termine / Atemschutzübung`), `3` (`Termine / Gerätepflege`), `5` (`Termine / Jugend`), `2` (`Termine / Monatsübung`)
  - **Media references (`django-filer` FK IDs — NOT direct file uploads!):**
    - `image` (`vForeignKeyRawIdAdminField` → `/admin/filer/image/` FK ID)
    - `image_text` (text, max 255 — caption/alt text)
    - `download` (`vForeignKeyRawIdAdminField` → `/admin/filer/file/` FK ID)
  - **Inline formset (`terminfile_set-*`):**
    - Management fields: `terminfile_set-TOTAL_FORMS`, `terminfile_set-INITIAL_FORMS`, `terminfile_set-MIN_NUM_FORMS`, `terminfile_set-MAX_NUM_FORMS`
    - Row/prefix fields: `file` (filer FK ID), `headline` (text, max 255), `order` (hidden int), `id` (hidden), `termin` (hidden FK ID)
    - **Rule:** Parse the existing HTML form on `GET` and preserve hidden/inline management fields (and any fields `terminator` doesn't own) when posting updates.
- **Image reuse advantage:** Because `image` and `terminfile_set-*-file` reference `django-filer` IDs, an image uploaded once to `django-filer` can be linked across every appointment using the same `EventProfile` without duplicating uploads.

### Still TBD for `django_cms`
- `GET /admin/termine/termin/` list HTML parsing for existing-event linking (if ever needed).
- Confirm whether `tags` / `pool` values are static and should be stored per `EventProfile`.

*(Verified via `select-image.hal`: selecting an existing `django-filer` image sets `image=<filer_id>` and optional `image_text` in `#termin_form`. Verified via `select-media-click-path.hal` and `media-search.hal`: browsing folders via `GET /admin/filer/folder/`, `GET /admin/filer/folder/<id>/list/`, `GET /admin/filer/folder/unfiled_images/`, and global search via `GET /admin/filer/folder/?q=<term>`.)*

---

## 3. Target 2 Spec — `json_api` (`www.heimat-info.de`)

Single-page web app on `https://www.heimat-info.de` calling a REST/JSON backend on Azure.

- **API Base URL:** `https://heimatinfo-api-platform.azurewebsites.net` (`TARGET_JSON_API_BASE_URL`)
- **Frontend Origin / Referer:** `https://www.heimat-info.de` (`TARGET_JSON_API_ORIGIN`)
- **Observed custom headers:**
  - `calleros: ""` (empty string)
  - `callertype: "web"`
  - `callerversion: "2.19.0"` (`TARGET_JSON_API_CALLER_VERSION`)
- **Auth mechanism (Important finding — token-based, NOT cookies):**
  - `POST /appuserauthentication/login` (`application/json`):
    - Request: `{ "emailaddress": "<str>", "password": "<str>" }`
    - Response (`200`):
      ```json
      {
        "userId": "<uuid>",
        "organizationIds": ["<uuid>"],
        "favoriteOrganizationId": null,
        "type": "Success",
        "accessToken": "<jwt, ~30m TTL>",
        "refreshToken": "<uuid, ~30d TTL>",
        "refreshTokenValidUntil": "<ISO-8601 UTC>"
      }
      ```
  - **Request auth header:** `Authorization: Bearer <accessToken>` (exact header was stripped by DevTools HAR sanitization — confirm during adapter spike).
  - **Token lifetime & refresh:** `accessToken` expires in **~30 minutes**; `refreshToken` expires in **~30 days**. Persisting both inside `Fernet`-encrypted `TargetSession.encrypted_auth_state` preserves Option A (zero stored passwords) while letting users stay connected for ~30 days via automatic refresh:
    - `POST /appuserauthentication/refresh-tokens/<refreshToken>/refresh` (verified via `open-after-inactivity.hal`; empty body / `Content-Length: 0`, no `Authorization` header required, standard `Origin`/`Referer`/`caller*` headers).
    - Response (`200`, `application/json`): same schema as login (`userId`, `organizationIds`, `favoriteOrganizationId`, `type: "Success"`, new `accessToken`, rotated `refreshToken`, and `refreshTokenValidUntil`).
    - Configured via `TARGET_JSON_API_REFRESH_PATH` (default `/appuserauthentication/refresh-tokens/{refresh_token}/refresh`).
- **Auth probe:** `GET /appusers/<userId>/organizations` (or `GET /organizations/<organizationId>`) → expect `200`.
  - **Organization ID:** Read from login response `organizationIds` (configurable via `TARGET_JSON_API_ORGANIZATION_ID` or `TARGET_JSON_API_JUGEND_ORGANIZATION_ID` if an account belongs to multiple organizations).
  - **Multiple heimat-info.de accounts:** `terminator` supports two independent `TargetSession` entries (`json_api` for **Feuerwehr Karlshuld** and `json_api_jugend` for **Jugendfeuerwehr**). Each appointment syncs to `django_cms` plus **one** selected heimat-info.de account (default: Feuerwehr Karlshuld), configurable per `EventProfile` and overridable per `Appointment`.
- **Endpoints:**
  - **List posts/events:** `GET /organizations/<organizationId>/posts?pageIndex=0&pageSize=10&postType=Default&postType=Rss`
    - Also supports filter query params: `categoryId`, `createdOnFrom`, `createdOnTo`, `eventStartMax`, `eventStartMin`, `excludeCategoryIds`, `searchphrase`, `status`.
    - Returns JSON array of post objects.
  - **Read single post / Existence check:** `GET /posts/<id>` → `200` JSON object (verified via `load-the-new-appointment-without-images.hal`; `404`, `204`, or empty/`null` response indicates missing).
  - **Create event:** `POST /posts/?sendToNewspaperResponsible=false&disablePushNotifications=<bool>` (`application/json`) → `200` JSON object.
    - Verified via `jugend-with-push.hal` (`disablePushNotifications=false`, push ON) and `jugend-without-push.hal` (`disablePushNotifications=true`, push OFF). `terminator` defaults to push OFF (`disablePushNotifications=true`), configurable per `EventProfile` and per `Appointment`.
    - Client supplies a generated UUID `id`!
    - Request schema:
      ```json
      {
        "id": "<uuid>",
        "organizationId": "<uuid>",
        "title": "<str>",
        "content": "<html str (observed: <p>, <strong>)>",
        "contentPreview": "",
        "attachments": [],
        "createdOn": null,
        "status": "Published",
        "type": "Event",
        "startDate": "<YYYY-MM-DDTHH:MM:SS.sssZ>",
        "endDate": "<YYYY-MM-DDTHH:MM:SS.sssZ>",
        "location": "<str (short address field, verified via update-appointment-with-short-address-field.hal)>",
        "externalId": null,
        "visibleUntil": null
      }
      ```
    - Response adds server-computed `contentPreview`, `createdOn` (ISO-UTC with fractional seconds), `scheduledPublishDate` (`null`), and normalizes `startDate`/`endDate` to ISO-UTC (`YYYY-MM-DDTHH:MM:SSZ`).
  - **Update event:** `PUT /posts/?sendToNewspaperResponsible=false&disablePushNotifications=<bool>` (`application/json`) → `200` JSON object.
    - Same schema as create, including `id`, `createdOn`, and `scheduledPublishDate` from the existing record (`GET /posts/<id>` before `PUT` avoids clobbering server fields).
    - Verified via `jugend-disable-push.hal`: updating an event with `disablePushNotifications=true` disables push notifications on update. `terminator` passes `disablePushNotifications=false` when push is enabled on the profile/appointment and `disablePushNotifications=true` when disabled (default).
  - **Delete event:** `DELETE /posts/<id>` → `200` (`true`).
  - **Push notification status helper:** `GET /posts/<id>/push-message-sent` → `200` (`bool`).
  - **Duplicate prevention (`externalId`):** Every post object exposes an `externalId` field (currently `null`). Confirm whether the API persists a string value (e.g., `google_event_id`) in `externalId` so `terminator` can match entries deterministically even after a DB reset.
- **Attachments schema (observed in existing list response):**
  ```json
  {
    "id": "<uuid>",
    "parentObjectId": "<uuid>",
    "url": "<str>",
    "filename": "<str>",
    "type": "Picture"
  }
  ```

- **Image / attachment upload flow (verified via `create-appointment-with-image.hal`):**
  1. Create/update the post via `POST /posts/` (with `"attachments": []`) or `PUT /posts/` to obtain/confirm `<post_id>`.
  2. Upload binary image via `POST /files/` (`multipart/form-data`, field name `file`) → returns `200 text/plain` with the Azure Blob URL (`https://heimatinfo.blob.core.windows.net/public/<uuid>.<ext>`).
  3. Link the uploaded file to the post via `POST /attachments/` (`application/json`):
     ```json
     {
       "id": "00000000-0000-0000-0000-000000000000",
       "type": "Picture",
       "parentObjectId": "<post_id>",
       "url": "<blob_url>",
       "filename": "<filename>"
     }
     ```
     → returns `200` JSON attachment object with its server-assigned `id`.

### Still TBD for `json_api`
- Confirm `DELETE /attachments/<id>` behavior when replacing or removing an image on an existing post.
- Confirm `Authorization: Bearer <accessToken>` header scheme and whether `callertype`/`callerversion` headers are enforced by the API.
- Confirm whether `externalId` is persisted cleanly and whether `postType` filter should include `Event` when listing existing appointments.
- Confirm behavior for **all-day events** (`endDate: null` was observed on an existing post in the list response).

---

## 4. Follow-Up HAR Captures Needed

To finish both adapters completely, please capture (same sanitization rules):
1. **`har/www.feuerwehr-karlshuld.de/`**
   - Upload an image into `django-filer` and attach it to a test `Termin` (`image` + optional `terminfile_set` inline file), then remove/replace it on update.
   - Open the `Termin` list page (`/admin/termine/termin/`) if not already captured cleanly.
2. **`har/www.heimat-info.de/`**
   - Create and update a test event **with image(s)** attached (and remove an image on update).
