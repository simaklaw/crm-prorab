"""Isolated D3 access-policy sandbox.

This module is a test harness only. It is deliberately not imported by server.py,
does not persist grants, and does not expose an HTTP or UI surface.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class AccessDenied(PermissionError):
    """Raised when an explicit sandbox grant does not cover the request."""


class ResourceKind(str, Enum):
    METADATA = "metadata"
    ORIGINAL = "original"


@dataclass(frozen=True)
class Scope:
    company_id: int
    project_id: int
    journal_id: int


@dataclass(frozen=True)
class Grant:
    user_id: int
    scope: Scope
    metadata: bool
    original: bool
    granted_by: int
    active: bool = True


@dataclass(frozen=True)
class AuditEvent:
    action: str
    actor_id: int
    user_id: int
    scope: Scope
    resource: str


@dataclass(frozen=True)
class JournalState:
    scope: Scope
    active: bool = True
    project_archived: bool = False


class SandboxAccessPolicy:
    """Explicit, exact-scope grants for synthetic D3 tests; default deny."""

    def __init__(self) -> None:
        self._grants: dict[tuple[int, Scope], Grant] = {}
        self._events: list[AuditEvent] = []

    @property
    def audit_events(self) -> tuple[AuditEvent, ...]:
        return tuple(self._events)

    def grant(
        self,
        *,
        actor_id: int,
        user_id: int,
        scope: Scope,
        metadata: bool = True,
        original: bool = False,
    ) -> None:
        if actor_id <= 0 or user_id <= 0:
            raise ValueError("Sandbox user identifiers must be positive")
        if not (metadata or original):
            raise ValueError("A grant must permit at least one resource")
        self._grants[(user_id, scope)] = Grant(
            user_id, scope, metadata, original, actor_id, True
        )
        self._events.append(AuditEvent("grant", actor_id, user_id, scope, "policy"))

    def revoke(self, *, actor_id: int, user_id: int, scope: Scope) -> None:
        grant = self._grants.get((user_id, scope))
        if grant is not None and grant.active:
            self._grants[(user_id, scope)] = Grant(
                grant.user_id, grant.scope, grant.metadata, grant.original,
                grant.granted_by, False
            )
        self._events.append(AuditEvent("revoke", actor_id, user_id, scope, "policy"))

    def require(
        self,
        *,
        user_id: int,
        requested_scope: Scope,
        journal: JournalState,
        resource: ResourceKind,
    ) -> None:
        if journal.scope != requested_scope:
            raise AccessDenied("Journal scope mismatch")
        if not journal.active or journal.project_archived:
            raise AccessDenied("Journal is inactive or its project is archived")
        grant = self._grants.get((user_id, requested_scope))
        if grant is None or not grant.active:
            raise AccessDenied("No active explicit grant")
        permitted = grant.metadata if resource is ResourceKind.METADATA else grant.original
        if not permitted:
            raise AccessDenied("Grant does not permit this resource")
        self._events.append(
            AuditEvent("read", user_id, user_id, requested_scope, resource.value)
        )
