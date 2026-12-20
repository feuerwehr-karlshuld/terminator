"""Template context processors for syncer."""
from __future__ import annotations

from django.conf import settings
from django.http import HttpRequest


def app_version(request: HttpRequest) -> dict[str, str]:
    return {"app_version": getattr(settings, "APP_VERSION", "dev")}
