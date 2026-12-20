# AGENTS.md

Instructions and shared context for AI assistants and developers working in this repository.

## Project Summary

`terminator` is a lean, containerized **Python + Django + SQLite** web app that:
1. Imports appointments from a public **Google Calendar `.ics` feed** (single source of truth).
2. Lets users enrich appointments via **reusable `EventProfile` records** (description + target taxonomy metadata, shared across recurring series and logically related single events, plus optional per-appointment `override_note`).
3. **Explicitly synchronizes** appointments (on user trigger: single item, selected, or all eligible upcoming) to two target websites:
   - `django_cms` — `www.feuerwehr-karlshuld.de` Django CMS admin HTML form `POST`.
   - `json_api` — `www.heimat-info.de` Azure JSON HTTP API (JWT auth).
4. Tracks **only appointments created by `terminator` itself** (stores `remote_id` in `TargetSyncState`; does **not** import or link pre-existing remote appointments).
5. Orchestrates interactive **username/password login forms** for both targets from inside its UI using **pass-through authentication** (Option A: never store target passwords; persist only `Fernet`-encrypted auth state).

## Current State

- **Phase:** **v1 complete** — live-verified appointment sync on both targets (`www.feuerwehr-karlshuld.de` and `www.heimat-info.de`), including `django-filer` / Media Picker image selection, `heimat-info.de` image attachment uploads, and the second `heimat-info.de` account (`json_api_jugend`) with push notification toggle.
- **Next / waiting on:** Non-urgent roadmap items have been closed/deferred in [docs/roadmap.md](docs/roadmap.md).

## Key Commands

```bash
# Run migrations
.venv/bin/python manage.py migrate

# Run tests
.venv/bin/python manage.py test

# Refresh calendar locally (never pushes to targets)
.venv/bin/python manage.py refresh_calendar

# Build container (Podman - user runs this; AI assistants must NOT run podman commands)
podman build -t terminator .
```

> **Important:** AI assistants must **not** run `podman` / `docker` commands (build, run, exec, logs, etc.). The user builds and runs containers themselves.

## Source-of-Truth Documentation

Read these before proposing or implementing changes:
- [README.md](README.md) — Overview, dev/test/container commands, and next steps.
- [docs/roadmap.md](docs/roadmap.md) — Living roadmap of completed, active, and planned features.
- [docs/architecture.md](docs/architecture.md) — Architecture, data model, sync semantics, container persistence, security model.
- [docs/target-integrations.md](docs/target-integrations.md) — Target auth flow, adapter contract, HAR capture checklist, and discovered endpoint specs.
- [.env.example](.env.example) — Canonical template of configurable environment variables (including the public Google Calendar `.ics` URL).

## Locked-In Decisions (Do Not Silently Change)

1. **Lean single-container architecture:** Python + Django + SQLite (WAL mode) + `httpx` + `beautifulsoup4` + `whitenoise` + `gunicorn`. Do not introduce Redis, Postgres, Celery, Node/SPA build pipelines, or Playwright/headless browsers unless a concrete requirement forces it.
2. **All persistent data on a mounted filesystem directory** (`DATA_DIR`, default `/data` in container, `./data` locally): SQLite DB (`/data/db.sqlite3` — mount the **directory**, not just the file, so WAL `-wal`/`-shm` files work) and uploaded media (`/data/media/`).
3. **HTTP container entrypoint:** App serves HTTP on `0.0.0.0:8000` inside the container and runs behind a reverse proxy for HTTPS in production. Cookie security, `CSRF_TRUSTED_ORIGINS`, and proxy headers are env-configurable.
4. **Option A auth (pass-through login):** Never persist target passwords in the database, files, or logs. Use credentials only in memory for the login `POST`, then persist only encrypted auth state (`Fernet` — session cookies for `django_cms`, JWT `accessToken` + `refreshToken` for `json_api`).
5. **Explicit sync only:** Saving on target sites publishes immediately. Neither Google Calendar refreshes nor profile edits may silently push to targets.
6. **Reusable metadata profiles:** Keep descriptions and target taxonomy on `EventProfile` (images will be added as `ProfileImage` in the next phase), linked from `Appointment` (via `recurring_event_id`, manual link, or title match rule), with optional `override_note` on `Appointment`.
7. **Self-managed remote lifecycle only:** Do not import or link pre-existing remote appointments. `terminator` only updates/verifies/deletes remote records identified by `TargetSyncState.remote_id` that it created itself.
8. **Safe deletions:** Disappeared/cancelled Google Calendar events become `pending_delete` for manual confirmation—do not silently delete live entries on targets.
9. **Google Calendar source:** Public `.ics` feed (`icalendar` + `recurring-ical-events`), configured via `GCAL_ICS_URL` in [.env.example](.env.example) / `.env`. Never commit it if switched to a private feed.
10. **Backward-compatible database changes & migrations (Live Production):** Because `terminator` is going live with persistent SQLite data, **every** database/model change must be backward-compatible and accompanied by committed Django migration scripts (`syncer/migrations/*.py`):
    - Always generate migrations with `.venv/bin/python manage.py makemigrations` (CI and `test_migrations.py` enforce `makemigrations --check --dry-run`).
    - New fields must be nullable (`null=True`) or have a safe `default=...` (or be populated via `migrations.RunPython`) so `python manage.py migrate --noinput` in `entrypoint.sh` succeeds non-interactively against existing data.
    - Never modify, squash destructively, or delete already-committed migrations; always add a new sequential migration, and avoid destructive column/table drops or renames that lose live data.
    - **Keep JSON backup export/import compatible (`syncer/backup.py`):** Every new `syncer` migration must also update `syncer/backup.py` (enforced by `test_backup_migration_guard`):
      - If the migration renames, splits, removes, or transforms exported fields, bump `EXPORT_SCHEMA_VERSION` and add a sequential `MIGRATORS[old_version]` pure-dict upgrader so older JSON backups auto-migrate on import (in both `replace_all` and `profiles_only` modes).
      - Update `VERIFIED_DJANGO_MIGRATION` to the new latest migration name once compatibility is verified.

## Security & Privacy Rules

- **Never commit or leak secrets:** `har/`, `*.har`, `*.hal`, `data/`, `.env`, `*.sqlite3*`, passwords, `Cookie`/`Set-Cookie` headers, `Authorization` headers, JWTs, refresh tokens, and CSRF tokens must never be committed or written into docs/code/logs.
- **When inspecting HAR files:** Extract only structural details (URL patterns, HTTP methods, content types, form field names, JSON schemas, redirect/status behavior). Never copy real cookies, tokens, passwords, UUIDs, or private user data into documentation or tests.
- **Log/error redaction:** Any stored `last_response_excerpt` or error log must go through `syncer.redaction.redact_text`.
- **No access-control/CAPTCHA bypasses:** If a target adds MFA, CAPTCHA, or anti-bot challenges, surface the error cleanly to the user and do not attempt to bypass it.

## Documentation Maintenance Rules

Keep documentation accurate as the project evolves:
- When updating architecture, models, env vars, or deployment config, update [docs/architecture.md](docs/architecture.md) in the same change.
- When HAR files are analyzed or target adapters change, record sanitized endpoint contracts, field mappings, and quirks in [docs/target-integrations.md](docs/target-integrations.md) (no secrets/cookies/tokens).
- Update [docs/roadmap.md](docs/roadmap.md) whenever features are completed, scoped, reprioritized, or added.
- Update **Current State** and **Next Steps** in both `README.md` and `AGENTS.md` when completing major milestones.
