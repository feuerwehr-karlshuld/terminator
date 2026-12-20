# terminator

A lean, self-hosted Django + SQLite web application that treats **Google Calendar as the single source of truth** for appointments, enriches them with reusable descriptions and taxonomy metadata, and **explicitly synchronizes** them to two websites with non-standard interfaces:

1. **Target 1 (`django_cms`):** `www.feuerwehr-karlshuld.de` (Django CMS admin HTML form `POST`).
2. **Target 2 (`json_api`):** `www.heimat-info.de` (REST/JSON HTTP API with JWT auth).

> **Status:** **v1 complete** — live-verified appointment sync to both target websites, including `django-filer` / Media Picker image selection, `heimat-info.de` image uploads, and `Jugendfeuerwehr` target + push notification support. Only appointments **created by `terminator` itself** are tracked and managed. See [docs/roadmap.md](docs/roadmap.md) for the full feature list and deferred items.

## Key Capabilities

- **Google Calendar as SSOT:** Reads the configured public `.ics` feed (`icalendar` + `recurring-ical-events`), expanding recurring series safely without auto-publishing changes.
- **Reusable Event Profiles:** Maintain shared descriptions and `django_cms` tags/pool categories once and assign them to recurring series (`recurring_event_id`) or standalone events (manual or auto-match rule), with optional per-date `override_note`.
- **Explicit Sync & Drift Detection:** SHA-256 payload hashing flips previously synced appointments to `out_of_sync` whenever Google Calendar or profile data changes. Nothing is pushed live until you click **Sync**.
- **In-App Pass-Through Login (Option A):** Username/password forms inside **Connections** authenticate both targets in memory only. Passwords are never stored; only `Fernet`-encrypted auth state (cookies for `django_cms`, JWT access/refresh tokens for `json_api`) is persisted.
- **Safe Deletions:** Cancelled or disappeared Google events are marked `pending_delete` for manual confirmation.
- **Single-Container, Filesystem Persistence:** Serves HTTP via Gunicorn + WhiteNoise and stores all persistent data (`/data/db.sqlite3` + WAL files + `/data/media/`) on one mounted host directory.

## Local Development & Tests

```bash
# Install dependencies (Python 3.12)
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt

# Configure local environment
cp .env.example .env
# Set DEBUG=true, DATA_DIR=./data, ADMIN_USERNAME, ADMIN_PASSWORD, SECRET_KEY, and COOKIE_ENCRYPTION_KEY in .env

# Run migrations and auto-provision admin user
.venv/bin/python manage.py migrate
.venv/bin/python manage.py initadmin

# Run automated tests
.venv/bin/python manage.py test

# Start dev server
.venv/bin/python manage.py runserver 0.0.0.0:8000
```

### CLI Management Commands

```bash
.venv/bin/python manage.py refresh_calendar   # Poll Google Calendar .ics into SQLite only
.venv/bin/python manage.py sync_pending       # Explicitly sync eligible pending/out-of-sync items
.venv/bin/python manage.py backup_db          # Consistent online SQLite backup under DATA_DIR/backups/
```

To keep the calendar list fresh automatically without ever pushing to targets, you can schedule `refresh_calendar` via host cron / systemd timer (e.g. `0 */2 * * * podman exec terminator python manage.py refresh_calendar`) or Windows Task Scheduler.

## Container Build & Run (Podman / Docker)

```bash
# Build image
podman build -t terminator .

# Prepare persistent directory & config
mkdir -p ./data
cp .env.example .env
# Edit .env: set ADMIN_USERNAME, ADMIN_PASSWORD, SECRET_KEY, COOKIE_ENCRYPTION_KEY, ALLOWED_HOSTS, CSRF_TRUSTED_ORIGINS

# Run container (mount the directory, not just db.sqlite3)
podman run -d --name terminator \
  --env-file .env \
  -p 8000:8000 \
  -v "$(pwd)/data:/data:Z" \
  terminator
```

*(The `initadmin` command runs automatically on startup via `entrypoint.sh` to provision the admin user from `ADMIN_USERNAME` and `ADMIN_PASSWORD`.)*

### Environment Variables (Minimal Production Set)

All settings from [.env.example](.env.example) are read from `os.environ` (`load_dotenv` does not override existing environment variables), so you can pass them directly via `-e`, Compose `environment:`, or your orchestrator without mounting a `.env` file.

Minimal mandatory variables for a production container (`DEBUG=false` by default):

| Variable | Purpose |
| --- | --- |
| `SECRET_KEY` | Django signing key (required when `DEBUG=false`; generate with `python -c "import secrets; print(secrets.token_urlsafe(50))"`) |
| `COOKIE_ENCRYPTION_KEY` | Fernet key for encrypting stored target auth state (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`) |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | Credentials for the auto-provisioned UI admin account (`initadmin`) |
| `GCAL_ICS_URL` | Google Calendar `.ics` feed URL (defaults to empty; required to import events) |
| `ALLOWED_HOSTS` / `CSRF_TRUSTED_ORIGINS` | Required if accessed via a hostname/reverse proxy other than `localhost:8000` (also set `USE_HTTPS_COOKIES=true` and `TRUST_PROXY_SSL_HEADER=true` behind HTTPS) |

Example without a `.env` file:

```bash
podman run -d --name terminator \
  -e SECRET_KEY="..." \
  -e COOKIE_ENCRYPTION_KEY="..." \
  -e ADMIN_USERNAME="terminator" \
  -e ADMIN_PASSWORD="..." \
  -e GCAL_ICS_URL="https://calendar.google.com/calendar/ical/.../basic.ics" \
  -e ALLOWED_HOSTS="terminator.example.org" \
  -e CSRF_TRUSTED_ORIGINS="https://terminator.example.org" \
  -e USE_HTTPS_COOKIES="true" \
  -e TRUST_PROXY_SSL_HEADER="true" \
  -p 8000:8000 \
  -v "$(pwd)/data:/data:Z" \
  ghcr.io/feuerwehr-karlshuld/terminator:latest
```

## Windows Installer & Service

For Windows hosts (e.g., running behind `bunkerweb-windows` on the same machine), GitHub Releases include `terminator-<version>-windows-amd64-setup.exe`:

- **Bundled isolated Python:** Ships a private Python 3.12 runtime under the install directory (`Program Files\Terminator\python`); does not require or modify system Python.
- **Configurable `DATA_DIR`:** Chosen during setup (default `C:\ProgramData\Terminator\data`), storing `db.sqlite3`, `media/`, `.env`, and service logs outside `Program Files` so upgrades preserve all data.
- **Interactive `.env` & reverse-proxy defaults:** Prompts for the admin account, public hostname, local port (`127.0.0.1:8000`), and Google Calendar `.ics` URL, auto-generating `SECRET_KEY` and `COOKIE_ENCRYPTION_KEY` and enabling `USE_HTTPS_COOKIES=true` and `TRUST_PROXY_SSL_HEADER=true`.
- **Windows Service (`TerminatorService`):** Managed via WinSW + Waitress (`terminator_project.windows_service`), starting automatically on boot.

To build the installer locally on Windows (requires Inno Setup 6 and Python 3.12):

```powershell
./packaging/windows/build_windows.ps1 -Version "0.1.0"
```

## Documentation

- [docs/roadmap.md](docs/roadmap.md) — Living feature roadmap (completed, in progress, and planned enhancements).
- [docs/architecture.md](docs/architecture.md) — Concept, data model, sync semantics, security design, and container persistence layout.
- [docs/target-integrations.md](docs/target-integrations.md) — Target adapter contracts and sanitized endpoint specs discovered from HARs.
- [.env.example](.env.example) — Configuration template for runtime, security, public Google Calendar `.ics` feed, sync windows, and target URLs.
- [AGENTS.md](AGENTS.md) — Guidelines and context for future coding/agent sessions.

## Next Steps

Version 1 is feature-complete for current needs, and non-urgent roadmap items have been closed/deferred in [docs/roadmap.md](docs/roadmap.md).
