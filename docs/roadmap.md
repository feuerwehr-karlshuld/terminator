# Roadmap

Living list of completed features, current work, and planned enhancements for `terminator`. Keep this file up to date as features are completed, scoped, or reprioritized.

> **Legend:** `[x]` Done · `[~]` In progress / needs live verification · `[ ]` Planned

---

## Completed — v1 (Core Sync Without Images)

- [x] **Lean single-container stack:** Python 3.12 + Django 5.2 + SQLite (WAL mode) + `httpx` + `beautifulsoup4` + WhiteNoise + Gunicorn (`gthread` with HTTP keep-alive).
- [x] **Filesystem persistence:** All state lives under `DATA_DIR` (`/data` in container, `./data` locally): `db.sqlite3` (+ WAL companion files) and `media/`.
- [x] **Production static asset handling:** `collectstatic` runs with `DEBUG=false` during Docker build with manifest assertion for WhiteNoise.
- [x] **Google Calendar ingestion (`.ics`):** Fetches public `GCAL_ICS_URL` (`icalendar` + `recurring-ical-events`), expands recurring events with deterministic instance IDs (`RECURRENCE-ID` aware), handles all-day exclusive `DTEND`s, and guards against empty-feed glitches.
- [x] **Reusable `EventProfile` records:** Configurable headline (`subtitle`), rich text (`text`), auto-match rules (`none` / `exact` / `prefix` / `contains`), default duration for time overrides, series default flag, and `django_cms` `tags`/`pool` taxonomy in `target_meta`.
- [x] **Explicit sync & SHA-256 drift detection:** Canonical payload hashing per target flips previously synced items to `out_of_sync` whenever Google Calendar, profile metadata, or overrides change; nothing auto-publishes.
- [x] **Self-managed remote lifecycle only:** Tracks `remote_id` in `TargetSyncState` only for appointments created by `terminator` itself (no import/linking of pre-existing entries).
- [x] **Safe deletions:** Cancelled or disappeared Google events are flagged `pending_delete` for manual confirmation.
- [x] **Option A pass-through target login:** Username/password forms in **Connections** authenticate in memory only and never store target passwords; only `Fernet`-encrypted auth state (cookies for `django_cms`, JWT/refresh tokens for `json_api`) is persisted.
- [x] **Secret redaction:** `syncer.redaction.redact_text` strips passwords, cookies, CSRF tokens, and JWTs from stored error excerpts.
- [x] **Rich-text & metadata overrides:** TinyMCE powers rich-text `text` editing (supported on both targets). Appointments allow overriding `title`, `start_at`, `end_at` (with profile defaults), `subtitle`, and `text` per occurrence without affecting the global profile.
- [x] **Target 1 adapter (`django_cms` — `www.feuerwehr-karlshuld.de`):** Login/auth probe, `#termin_form` scraping preserving hidden/inline/existing fields, `_continue=1` remote ID capture, `302`-vs-`200` error detection, update, delete (`post=yes`), verify remote, and CAPTCHA/MFA detection. Maps `subtitle` to `description_text` and rich-text `text` to `body_text`.
- [x] **Target 2 adapter (`json_api` — `www.heimat-info.de`):** JWT login, local `exp` expiry check, `POST`/`PUT` preserving `attachments` and `createdOn`, `externalId`, default `disablePushNotifications=true`, delete, and verify remote. Maps `subtitle` as `<strong>` headline and rich-text `text` into `content`.
- [x] **Web UI & CLI:** Login-protected views (Appointments list/filters/search/bulk actions, Appointment Detail with dry-run payload preview, Event Profiles CRUD, Connections), Django Admin registration, and CLI commands (`refresh_calendar`, `sync_pending`, `initadmin`).
- [x] **Env-driven admin provisioning:** `initadmin` runs on container startup to create/update the superuser from `ADMIN_USERNAME` and `ADMIN_PASSWORD`.
- [x] **Automated tests:** 20 unit tests covering crypto, redaction, hashing, `.ics` import/drift/safety guard, mocked target adapters, services, `initadmin`, and view rendering.
- [x] **First live milestone:** Successfully created a real appointment on **both** `www.feuerwehr-karlshuld.de` and `www.heimat-info.de`.

---

## Current Focus — v1.x (Live Verification & Hardening)

- [~] **Live smoke test remaining lifecycle actions** on both targets: update an existing `terminator`-created appointment, verify remote existence, and delete a test appointment.
- [ ] **Verify `heimat-info.de` `externalId` persistence** and `disablePushNotifications` behavior on live updates.
- [ ] **Verify `feuerwehr-karlshuld.de` rendering** of `body_text` HTML, `description_text`, `slug`, `tags`, and `pool` on the live site (and refine field mappings if needed).
- [x] **Confirm reliable local container access** after switching Gunicorn to `gthread` keep-alive.

---

## Planned — v2 (Images & Seamless Auth)

- [x] **Filer-linked images on `EventProfile` & `Appointment` overrides:** Paste a `feuerwehr-karlshuld.de` Filer admin URL (`/admin/filer/image/<id>/change/`) or direct `/media/filer_public/...` URL + Filer ID, or browse/search `django-filer` folders directly via the built-in Media Picker modal (`select-media-click-path.hal`, `media-search.hal`); `terminator` extracts the Filer ID, downloads and caches the image locally under `/data/media/images/` for UI preview, and includes `image_sha256` / `django_cms_filer_id` in payload drift hashing.
- [x] **`django-filer` reference sync (`django_cms`):** Verified via `select-image.hal`; sends `image` (Filer ID) and `image_text` in `#termin_form` without re-uploading to `feuerwehr-karlshuld.de`.
- [x] **Image attachment upload (`json_api`):** Verified via `create-appointment-with-image.hal`; uploads the locally cached image via `POST /files/` + `POST /attachments/` (`type: "Picture"`).
- [x] **Second `heimat-info.de` account (`json_api_jugend`) & push notification toggle:** Supports independent login for **Feuerwehr Karlshuld** (default) and **Jugendfeuerwehr** (`heimat_info_target`) plus per-profile/per-appointment mobile push notification toggle (`heimat_info_push`, default off, verified via `jugend-with-push.hal`, `jugend-without-push.hal`, `jugend-disable-push.hal`).
- [ ] **Automatic `heimat-info.de` JWT token refresh:** Capture follow-up sanitized HAR for the refresh endpoint so users stay connected for ~30 days (using encrypted `refreshToken`, still zero stored passwords).

---

## Planned — v3 (UX, Operations & Nice-to-Haves)

- [ ] **Scheduled Google Calendar refresh:** Optional cron / systemd timer (or in-container scheduler) running `refresh_calendar` periodically (never auto-syncs to targets).
- [ ] **Appointments UI polish:** Select-all checkbox, inline profile quick-assign dropdown, per-target sync buttons directly in the list view, and clearer `pending_delete` confirmation workflow.
- [ ] **Sync audit log:** Lightweight history table recording who triggered sync/delete actions, when, target, and outcome (redacted).
- [ ] **Batch remote verification ("Verify all synced"):** Check that all `terminator`-created `remote_id`s still exist on both target websites.
- [ ] **Per-appointment image override:** Optional extra/override image on an individual occurrence without duplicating its `EventProfile`.
- [ ] **Production deployment & backup guide:** Sample reverse-proxy config (Caddy/Nginx with HTTPS headers) and SQLite online backup script for `/data`.

---

## Explicitly Out of Scope

- Storing target website passwords (Option A pass-through auth remains locked in).
- Auto-publishing Google Calendar refreshes or profile edits without explicit user action.
- Importing or managing pre-existing remote appointments not created by `terminator`.
- Bypassing MFA, CAPTCHA, or anti-bot challenges.
