"""Shared DTOs and base contract for target synchronization adapters."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from syncer.hashing import SyncPayload
from syncer.models import AuthStatus


@dataclass
class LoginResult:
    ok: bool
    auth_state: dict[str, Any] = field(default_factory=dict)
    account_label: str = ""
    token_expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None
    error: str = ""


@dataclass
class AuthCheckResult:
    status: str  # AuthStatus value
    error: str = ""
    token_expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None

    @property
    def is_connected(self) -> bool:
        return self.status == AuthStatus.CONNECTED


@dataclass
class SyncResult:
    ok: bool
    remote_id: str = ""
    error: str = ""
    response_excerpt: str = ""
    auth_expired: bool = False
    not_found: bool = False


@dataclass
class RemoteCheckResult:
    exists: bool | None  # None when check failed (e.g. auth expired / network error)
    error: str = ""
    auth_expired: bool = False


class TargetAdapter(ABC):
    """Contract implemented by each target website adapter."""

    target: str

    @abstractmethod
    def login(self, username: str, password: str) -> LoginResult:
        """Authenticate using in-memory credentials (never persisted)."""

    @abstractmethod
    def check_auth(self, auth_state: dict[str, Any]) -> AuthCheckResult:
        """Verify whether the persisted auth state is still valid."""

    def refresh_auth(self, auth_state: dict[str, Any]) -> LoginResult | None:
        """Optionally refresh expired auth_state without user credentials. Return None if unsupported."""
        return None

    @abstractmethod
    def create(self, auth_state: dict[str, Any], payload: SyncPayload) -> SyncResult:
        """Create a new remote appointment and return its remote_id."""

    @abstractmethod
    def update(
        self, auth_state: dict[str, Any], remote_id: str, payload: SyncPayload
    ) -> SyncResult:
        """Update an existing remote appointment created by terminator."""

    @abstractmethod
    def delete(self, auth_state: dict[str, Any], remote_id: str) -> SyncResult:
        """Delete a remote appointment created by terminator."""

    @abstractmethod
    def verify_remote(
        self, auth_state: dict[str, Any], remote_id: str
    ) -> RemoteCheckResult:
        """Check whether a remote appointment created by terminator still exists."""
