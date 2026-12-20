FROM python:3.12-slim

ARG APP_VERSION=dev

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    APP_VERSION=${APP_VERSION} \
    GUNICORN_BIND=0.0.0.0:8000 \
    GUNICORN_WORKERS=1 \
    GUNICORN_THREADS=4

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY manage.py entrypoint.sh ./
COPY terminator_project ./terminator_project
COPY syncer ./syncer

RUN chmod +x /app/entrypoint.sh \
    && SECRET_KEY=build-only-placeholder DEBUG=false python manage.py collectstatic --noinput \
    && test -f /app/staticfiles/staticfiles.json \
    && mkdir -p /data/media \
    && useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app /data

USER appuser

VOLUME ["/data"]
EXPOSE 8000

ENTRYPOINT ["/app/entrypoint.sh"]
