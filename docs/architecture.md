# Architecture & Concept

## 1. Goals & Principles

- **Lean & maintainable:** Prefer standard, well-known Python/Django components over distributed services or multi-tool low-code stacks.
- **Single container, mounted persistence:** Run as one container serving HTTP; persist all state (database + media files) on a mounted host directory.
- **Google Calendar is SSOT:** Calendar timing, title, location, and cancellation state originate from Google Calendar.
- **Explicit publishing:** Nothing is pushed live to target websites automatically. All target writes are explicitly triggered from the web UI.
- **Minimal credential exposure:** Target passwords are never stored; only encrypted session cookies are persisted.

## 2. High-Level Architecture

```mermaid
flowchart LR
    GC[Google Calendar<br/>ICS feed or API] -->|poll / manual refresh| APP[terminator<br/>Django + Gunicorn]
    USER[User Browser] -->|HTTP / HTTPS via proxy| APP
    APP <-->|read / write| DATA["Mounted Volume (/data)<br/>db.sqlite3 + media/"]
    APP -->|explicit sync<br/>encrypted cookies| T1[Target 1:<br/>Django CMS Admin Form]
    APP -->|explicit sync<br/>encrypted JWT/refresh token| T2[Target 2:<br/>JSON HTTP API]
```

## 3. Technology Stack

| Layer | Component | Rationale |
|---|---|---|
| Web framework & UI | **Django** + **Django Admin** (plus minimal custom views/HTMX) | Built-in auth, forms, migrations, file/image handling, filtering, bulk actions, and admin UI with no JS build step. |
| Database | **SQLite** (WAL mode) | File-based, zero separate DB server, simple backups, plenty fast for appointment scale. |
| Image storage | Local filesystem + **Pillow** | Stored under `/data/media/`; supports validation and optional resizing before upload. |
| HTTP & HTML parsing | **httpx** + **beautifulsoup4** | Cookie jars, multipart uploads, CSRF scraping, Django admin form parsing and error detection. |
| Secret encryption | **cryptography** (`Fernet`) | Encrypts target auth state (session cookies or JWT access/refresh tokens) at rest using an env-supplied key. |
| Calendar ingestion | `icalendar` + `recurring-ical-events` | Reads the configured public Google Calendar `.ics` feed (`GCAL_ICS_URL`) with zero Google Cloud setup. |
| App server | **Gunicorn** (HTTP) | Standard WSGI server inside the container. |
| Background refresh | Cron/timer or lightweight SQLite queue (`django-q2` / `huey`) | No Redis/Celery needed. Periodic calendar refresh only; target syncs remain explicit. |

### Why not alternatives?

- **n8n + PocketBase/Directus/Baserow:** Stateful HTML form scraping (CSRF tokens, hidden/inline formsets, `302`-vs-`200` error detection, cookie expiry) is harder to test, debug, and maintain in visual nodes than in typed Python adapters, and requires maintaining multiple services.
- **Separate SPA (React/Vue) + API:** Adds Node/build overhead and API duplication for a small internal tool.
- **Always-on headless browser (Playwright + noVNC):** Unnecessary resource and maintenance overhead for standard username/password login forms.

## 4. Data Model

Core insight: **decouple reusable metadata (`EventProfile`) from calendar occurrences (`Appointment`)**. This covers both genuine Google Calendar recurring series and standalone single events that logically belong together.

```mermaid
erDiagram
    EVENT_PROFILE ||--o{ PROFILE_IMAGE : has
    EVENT_PROFILE ||--o{ APPOINTMENT : "provides default metadata"
    APPOINTMENT ||--o{ TARGET_SYNC_STATE : "tracked per target"

    EVENT_PROFILE {
        int id PK
        string name
        string override_title
        string subtitle
        string location "optional default short address"
        text text
        int default_duration_minutes "nullable"
        string match_mode
        string match_pattern
        json target_meta "optional tags/pool IDs, filer refs"
        string heimat_info_target "json_api | json_api_jugend"
        bool heimat_info_push "default false"
        bool is_default_for_series
    }
    PROFILE_IMAGE {
        int id PK
        int profile_id FK
        file image
        string caption
        int sort_order
        string sha256
    }
    APPOINTMENT {
        int id PK
        string google_event_id UK
        string recurring_event_id "nullable"
        int profile_id FK "nullable"
        string title
        datetime start_at
        datetime end_at
        bool all_day
        string location
        text google_description
        string override_title
        string override_location
        string override_subtitle
        text override_text
        time override_start_time "nullable, keeps Google date fixed"
        time override_end_time "nullable, keeps Google date fixed"
        string override_heimat_info_target "blank | json_api | json_api_jugend"
        bool override_heimat_info_push "nullable"
        string source_status "confirmed | cancelled"
        bool sync_enabled
    }
    TARGET_SYNC_STATE {
        int id PK
        int appointment_id FK
        string target "django_cms | json_api | json_api_jugend"
        string remote_id "nullable"
        string status "pending | out_of_sync | synced | error | pending_delete"
        string last_synced_hash
        datetime last_synced_at
        text last_error
        text last_response_excerpt
    }
    TARGET_SESSION {
        string target PK "django_cms | json_api | json_api_jugend"
        blob encrypted_auth_state "cookies (django_cms) or JWT/refresh tokens (json_api)"
        string auth_status "connected | expired | error | not_signed_in"
        datetime last_verified_at
        text last_error
    }
```

### Metadata Reuse & Assignment Rules

1. **Create once:** Define an `EventProfile` (e.g., name, rich/plain description, ordered images with SHA-256 checksums).
2. **Assign to appointments:**
   - **Automatic (recurring series):** Match on `recurring_event_id` when using Google Calendar API (or series UID in `.ics`).
   - **Automatic (single events acting as a series):** Optional simple `match_rule` (e.g., exact or prefix/contains match on appointment title).
   - **Manual:** Dropdown assignment or bulk action in the Appointments view.
3. **Per-date tweaks:** Optional `override_note` on `Appointment` allows adding date-specific context without cloning the whole profile.
4. **Cascade drift detection:** Updating an `EventProfile` description or image immediately causes every linked eligible `Appointment` to recompute its outgoing payload hash and flip to `out_of_sync`.

## 5. Google Calendar Ingestion

**Selected approach:** Public **`.ics` feed** (`icalendar` + `recurring-ical-events`), configured via `GCAL_ICS_URL` in [.env.example](../.env.example) / `.env`:
- Zero Google Cloud project and no OAuth token management.
- Supports recurring event expansion cleanly (plus series UID tracking for linking `EventProfile` records).
- Read-only polling (`GCAL_POLL_INTERVAL_MINUTES`) plus a manual **"Refresh from Google Calendar"** button in the UI.
- If the calendar is ever made private, switch to either a private `.ics` URL (stored **only** in `.env`, never committed) or the Google Calendar API with a read-only service account.

Google push webhooks are intentionally skipped—they require public HTTPS and 7-day channel renewal, which is unnecessary complexity here.

## 6. Sync Semantics & Safety

- **Explicit sync only:** Refreshing from Google Calendar or editing `EventProfile` / `Appointment` data updates local state only. Live target updates occur strictly when the user clicks:
  - **Sync now** (single appointment, per target or both targets), or
  - **Sync all** (all eligible `pending` / `out_of_sync` appointments).
- **Outgoing payload hash (drift detection):** Compute SHA-256 over the canonical outgoing payload per target (calendar fields + resolved profile description + `override_note` + ordered image checksums). Compare against `TargetSyncState.last_synced_hash`.
- **Eligible sync window:** Default to upcoming appointments (e.g., today − configurable buffer onward) plus a per-appointment `sync_enabled` flag so past or private entries are not accidentally pushed.
- **Self-managed remote entries only:** `terminator` tracks only remote appointments created by itself (via `TargetSyncState.remote_id`). Pre-existing appointments on target sites are intentionally not imported or modified.
- **Safe deletions:** If an appointment disappears from Google Calendar or is cancelled, flag its synced targets as `pending_delete` for manual confirmation rather than silently deleting live entries.
- **Sequential target calls:** Sync items sequentially with a small configurable delay to avoid overloading the target websites or triggering CSRF/rate-limit issues.
- **Dry-run / preview:** Support rendering/logging the exact outgoing payload (redacted of cookies/tokens) to simplify adapter debugging and target upgrades.
- **Auth pre-flight & early abort:** Call `check_auth()` before batch syncs. On `401`, `403`, or redirect to `/login/`, abort that target immediately, mark `TargetSession` as `expired`, and mark any eligible appointments that needed syncing to that target as `error` (so partial failures across targets never leave failed appointments looking "in sync").
- **Remote existence check:** Verify `terminator`-created `remote_id`s per target (`Check` in column headers, `Check remote`, `Check selected`, or `Verify remote` on detail) by fetching the remote record without comparing contents; if missing (`404`, `204`, or Django Admin `302` redirect), clear `remote_id` / `last_synced_hash` and mark `out_of_sync` for re-sync.

## 7. Web UI Surface

Three focused views (built primarily on Django Admin + targeted custom views):

1. **Appointments:**
   - Filterable/searchable list (default: upcoming).
   - Columns: date/time, title, assigned `EventProfile`, status badge for each target (`django_cms`, `json_api`), sync toggle.
   - Actions: **Refresh from Google Calendar**, **Sync now** (single row), **Sync selected / Sync all**, **Check remote / Check selected** (plus per-target **Check** in column headers), **Assign profile**.
   - Detail view: read-only Google Calendar fields, profile selector, per-appointment overrides (title, start/end time keeping the Google date fixed, location/short address, subtitle, text), **Save as new profile** / **Update profile** actions, and per-target sync status/error details (`last_response_excerpt`).
2. **Event Profiles:**
   - Edit reusable description and manage ordered images (upload, preview, reorder, delete, caption/alt text).
   - Optional `match_rule` for auto-linking standalone events.
   - List of linked appointments.
3. **Connections:**
   - One card per target (`django_cms`, `json_api`).
   - Shows connection status (`connected` / `expired` / `error` / `not_signed_in`), last verified timestamp, and error summary.
   - Username + password form + **Sign in**, **Test session**, and **Sign out** buttons (pass-through auth; passwords never saved).
   - Optional manual resume if redirected during a sync attempt with an expired session.

## 8. Container Deployment & Persistence

The application runs as a **single container** published over **HTTP** (typically behind a reverse proxy terminating TLS in production).

### Filesystem Persistence Layout

Mount a single host directory to `/data` (configurable via `DATA_DIR`):

```text
/data/
├── db.sqlite3       # SQLite database (plus WAL companion files)
├── db.sqlite3-wal   # Created automatically in WAL mode
├── db.sqlite3-shm   # Created automatically in WAL mode
└── media/           # Uploaded ProfileImage files
```

> **Important:** Mount the **directory** (`/data`), not just the single file `db.sqlite3`. SQLite WAL mode writes `-wal` and `-shm` companion files alongside the main DB file.

### Planned Container & Runtime Settings

- **Listen address:** HTTP on `0.0.0.0:8000` (configurable port mapping on host/reverse proxy).
- **Backup strategy:**
  - **SQLite online backup:** `manage.py backup_db` uses Python's `sqlite3.Connection.backup()` API to snapshot `db.sqlite3` (including WAL state) under `DATA_DIR/backups/`.
  - **Portable JSON Export / Import (`/data/`):** Exports `EventProfile`, `Appointment`, and `TargetSyncState` (excluding local media binaries and encrypted `TargetSession` secrets), supporting **Import Only Profiles** (merge/override by name, keeping local-only items) and **Import Everything** (replace all). Missing local images are re-downloaded automatically on sync or on demand.
  - **Automatic backup schema upgrades:** `syncer/backup.py` tags exports with `version` (`EXPORT_SCHEMA_VERSION`) and `django_migration` (`VERIFIED_DJANGO_MIGRATION`), running any registered `MIGRATORS` (`v1 -> v2 -> ...`) sequentially on import. `test_backup_migration_guard` enforces keeping `VERIFIED_DJANGO_MIGRATION` and `MIGRATORS` in sync whenever new `syncer/migrations/` are added.
- **Non-root container user:** Ensure the mounted `/data` directory is writable by the container UID/GID.
- **Environment variables:** Canonical template lives in [.env.example](../.env.example) (copy to gitignored `.env` for deployments):

| Variable | Purpose |
|---|---|
| `DATA_DIR` | Persistent storage root (default `/data`). |
| `TIME_ZONE`, `DEBUG`, `LOG_LEVEL` | Django runtime localization & logging settings. |
| `GUNICORN_BIND`, `GUNICORN_WORKERS` | HTTP bind address (`0.0.0.0:8000`) and worker count. |
| `SECRET_KEY` | Django cryptographic signing key (secret). |
| `COOKIE_ENCRYPTION_KEY` | `Fernet` key for encrypting `TargetSession.encrypted_cookies` (secret). |
| `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS` | Allowed hosts and CSRF origin URL(s) (especially behind a reverse proxy). |
| `USE_HTTPS_COOKIES`, `TRUST_PROXY_SSL_HEADER` | Enable secure cookies and proxy SSL header when published over HTTPS. |
| `GCAL_ICS_URL` | Public Google Calendar `.ics` feed URL (keep secret only in `.env` if ever switched to private). |
| `GCAL_TIMEOUT_SECONDS`, `GCAL_POLL_INTERVAL_MINUTES` | Feed fetch timeout and background refresh interval. |
| `SYNC_PAST_DAYS`, `SYNC_FUTURE_DAYS` | Default eligible date window relative to today. |
| `SYNC_REQUEST_DELAY_SECONDS`, `HTTP_TIMEOUT_SECONDS` | Target pacing delay and outbound HTTP timeout. |
| `TARGET_DJANGO_CMS_ENABLED`, `TARGET_DJANGO_CMS_BASE_URL` | Enable toggle and base URL for Target 1 (`https://www.feuerwehr-karlshuld.de`). |
| `TARGET_JSON_API_ENABLED`, `TARGET_JSON_API_BASE_URL`, `TARGET_JSON_API_ORIGIN`, `TARGET_JSON_API_CALLER_VERSION`, `TARGET_JSON_API_ORGANIZATION_ID`, `TARGET_JSON_API_DISABLE_PUSH`, `TARGET_JSON_API_SEND_TO_NEWSPAPER` | Target 2 API settings, caller headers, org selection, and push/newspaper notification flags. |

### Windows Service Deployment

On Windows, `terminator` can also be installed via the Inno Setup package (`packaging/windows/terminator.iss`):
- Runs as `TerminatorService` (WinSW + Waitress) using a private, bundled Python 3.12 embeddable runtime (`python.exe -I`).
- Binds to `127.0.0.1:8000` by default behind a same-host HTTPS reverse proxy (`bunkerweb-windows`), with `USE_HTTPS_COOKIES=true` and `TRUST_PROXY_SSL_HEADER=true`.
- Loads `.env` from the user-configured `DATA_DIR` (`settings.py` checks `DATA_DIR/.env` before `BASE_DIR/.env`), keeping `Program Files` read-only and preserving all data and config across upgrades.

## 9. Security Model

- **Protect `terminator` itself:** Requires login, CSRF protection enabled, and should sit behind HTTPS (reverse proxy) or VPN in production because logged-in users can trigger writes to both target sites.
- **Pass-through target login (Option A):** Target credentials are processed strictly in memory during `login()` and never persisted.
- **Encrypted auth state storage:** `TargetSession.encrypted_auth_state` is encrypted with `Fernet` using `COOKIE_ENCRYPTION_KEY` (stores session cookies for `django_cms` and JWT `accessToken` + `refreshToken` for `json_api`).
- **Least-privilege target accounts:** Recommend using dedicated editor accounts on both targets (not superuser accounts).
- **Redaction:** Never write passwords, login request bodies, `Cookie`/`Set-Cookie` headers, `Authorization` headers, or CSRF tokens to logs or `last_response_excerpt`.
- **No anti-bot/CAPTCHA bypass:** If a target introduces CAPTCHA/MFA, surface the error clearly rather than attempting to bypass it.
