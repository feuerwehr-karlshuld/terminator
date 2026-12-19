"""Target adapter package."""
from .base import (
    AuthCheckResult,
    LoginResult,
    RemoteCheckResult,
    SyncResult,
    TargetAdapter,
)
from .django_cms import DjangoCmsAdapter
from .json_api import JsonApiAdapter

__all__ = [
    "AuthCheckResult",
    "DjangoCmsAdapter",
    "JsonApiAdapter",
    "LoginResult",
    "RemoteCheckResult",
    "SyncResult",
    "TargetAdapter",
]
