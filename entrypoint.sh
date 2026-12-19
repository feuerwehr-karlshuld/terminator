#!/usr/bin/env sh
set -eu

DATA_DIR="${DATA_DIR:-/data}"
mkdir -p "${DATA_DIR}/media"

python manage.py migrate --noinput
python manage.py initadmin

exec gunicorn terminator_project.wsgi:application \
  --bind "${GUNICORN_BIND:-0.0.0.0:8000}" \
  --workers "${GUNICORN_WORKERS:-1}" \
  --worker-class "${GUNICORN_WORKER_CLASS:-gthread}" \
  --threads "${GUNICORN_THREADS:-4}" \
  --keep-alive "${GUNICORN_KEEP_ALIVE:-5}" \
  --timeout 120 \
  --access-logfile - \
  --error-logfile -
