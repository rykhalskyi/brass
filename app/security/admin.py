"""Control-plane admin authentication and RBAC (Phase 5 / A1, D-28)."""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from fastapi import Request

from ..config import Settings
from .auth import AuthenticationError

ADMIN_REQUIRED_ROLE_ATTR = "admin_required_role"
_PRINCIPAL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class AdminRole(StrEnum):
    VIEWER = "viewer"
    OPERATOR = "operator"
    ADMIN = "admin"

    @property
    def rank(self) -> int:
        return _ROLE_RANK[self]

    def allows(self, required: AdminRole) -> bool:
        return self.rank >= required.rank


_ROLE_RANK = {
    AdminRole.VIEWER: 0,
    AdminRole.OPERATOR: 1,
    AdminRole.ADMIN: 2,
}


class AdminAuthenticationError(AuthenticationError):
    def __init__(self, message: str = "unauthorized", *, reason: str = "invalid_token") -> None:
        super().__init__(message, status_code=401)
        self.reason = reason


class AdminAuthorizationError(Exception):
    def __init__(self, message: str = "insufficient admin role") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = 403


@dataclass(frozen=True)
class AdminPrincipal:
    id: str
    role: AdminRole
    auth_method: str = "bearer"

    @property
    def actor(self) -> str:
        return f"admin:{self.id}"


@dataclass(frozen=True)
class _TokenEntry:
    digest: bytes = field(repr=False)
    principal: AdminPrincipal


@dataclass(frozen=True)
class AdminAuthenticator:
    enabled: bool
    entries: tuple[_TokenEntry, ...] = field(default_factory=tuple, repr=False)

    @classmethod
    def from_settings(cls, settings: Settings) -> AdminAuthenticator:
        raw_value = settings.brass_admin_tokens
        raw = raw_value.get_secret_value() if raw_value is not None else ""
        if not raw.strip():
            return cls.disabled()
        entries = _parse_admin_entries(
            raw,
            request_tokens=_configured_request_tokens(settings),
        )
        if not entries:
            return cls.disabled()
        return cls(enabled=True, entries=entries)

    @classmethod
    def disabled(cls) -> AdminAuthenticator:
        return cls(enabled=False, entries=())

    def authenticate(self, headers: Mapping[str, str]) -> AdminPrincipal:
        if not self.enabled:
            raise AdminAuthenticationError("unauthorized", reason="admin_auth_disabled")

        normalized = {key.lower(): value for key, value in headers.items()}
        header = normalized.get("authorization", "").strip()
        scheme, _, token = header.partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            raise AdminAuthenticationError("missing admin bearer token", reason="missing_token")

        digest = hashlib.sha256(token.encode("utf-8")).digest()
        matched: AdminPrincipal | None = None
        for entry in self.entries:
            if secrets.compare_digest(digest, entry.digest):
                matched = entry.principal
        if matched is None:
            raise AdminAuthenticationError("invalid admin bearer token", reason="invalid_token")
        return matched


class AdminAuthorizer:
    def can(self, principal: AdminPrincipal, required: AdminRole) -> bool:
        return principal.role.allows(required)


def _configured_request_tokens(settings: Settings) -> tuple[str, ...]:
    values: list[str] = []
    if settings.brass_api_token:
        values.append(settings.brass_api_token)
    if settings.brass_api_tokens:
        for entry in settings.brass_api_tokens.split(","):
            entry = entry.strip()
            if not entry or ":" not in entry:
                continue
            _, token = entry.split(":", 1)
            token = token.strip()
            if token:
                values.append(token)
    return tuple(values)


def _parse_admin_entries(
    raw: str, *, request_tokens: tuple[str, ...]
) -> tuple[_TokenEntry, ...]:
    entries: list[_TokenEntry] = []
    roles_by_principal: dict[str, AdminRole] = {}
    seen_digests: set[bytes] = set()

    for index, raw_entry in enumerate(raw.split(","), start=1):
        entry = raw_entry.strip()
        if not entry:
            continue
        parts = entry.split(":", 2)
        if len(parts) != 3:
            raise ValueError(
                f"BRASS_ADMIN_TOKENS entry {index} must be principal_id:role:token"
            )
        principal_id, role_text, token = (part.strip() for part in parts)
        if not principal_id or not token:
            raise ValueError(
                f"BRASS_ADMIN_TOKENS entry {index} must be principal_id:role:token"
            )
        if not _PRINCIPAL_ID_RE.fullmatch(principal_id):
            raise ValueError(f"BRASS_ADMIN_TOKENS entry {index} has invalid principal id")
        try:
            role = AdminRole(role_text.lower())
        except ValueError:
            raise ValueError(f"BRASS_ADMIN_TOKENS entry {index} has unknown role") from None

        existing_role = roles_by_principal.get(principal_id)
        if existing_role is not None and existing_role != role:
            raise ValueError(
                f"BRASS_ADMIN_TOKENS principal {principal_id!r} has conflicting roles"
            )
        roles_by_principal[principal_id] = role

        if any(
            secrets.compare_digest(token.encode("utf-8"), configured.encode("utf-8"))
            for configured in request_tokens
        ):
            raise ValueError(
                f"BRASS_ADMIN_TOKENS entry {index} collides with a request API token"
            )

        digest = hashlib.sha256(token.encode("utf-8")).digest()
        if digest in seen_digests:
            raise ValueError(f"BRASS_ADMIN_TOKENS entry {index} duplicates an admin token")
        seen_digests.add(digest)
        entries.append(
            _TokenEntry(digest=digest, principal=AdminPrincipal(id=principal_id, role=role))
        )

    return tuple(entries)


def build_admin_authenticator(settings: Settings) -> AdminAuthenticator:
    return AdminAuthenticator.from_settings(settings)


def _audit_admin_denied(
    *,
    event: str,
    actor: str | None = None,
    role: str | None = None,
    reason: str | None = None,
    request: Request,
) -> None:
    from ..services.audit import audit_admin_event

    audit_admin_event(
        event=event,
        outcome="denied",
        actor=actor,
        role=role,
        reason=reason,
        path=str(request.url.path),
        method=request.method,
    )


def _get_admin_principal(request: Request) -> AdminPrincipal:
    cached = getattr(request.state, "admin_principal", None)
    if isinstance(cached, AdminPrincipal):
        return cached

    authenticator = getattr(request.app.state, "admin_authenticator", None)
    if authenticator is None:
        authenticator = AdminAuthenticator.disabled()
    try:
        principal = authenticator.authenticate(request.headers)
    except AuthenticationError as exc:
        reason = getattr(exc, "reason", "authentication_failed")
        if reason != "admin_auth_disabled":
            _audit_admin_denied(
                event="admin_auth",
                reason=reason,
                request=request,
            )
        raise
    request.state.admin_principal = principal
    return principal


async def require_admin_identity(request: Request) -> AdminPrincipal:
    return _get_admin_principal(request)


def require_admin(required: AdminRole) -> Callable[[Request], Awaitable[AdminPrincipal]]:
    authorizer = AdminAuthorizer()

    async def dependency(request: Request) -> AdminPrincipal:
        principal = _get_admin_principal(request)
        if not authorizer.can(principal, required):
            _audit_admin_denied(
                event="admin_authorization",
                actor=principal.actor,
                role=principal.role.value,
                reason="insufficient_role",
                request=request,
            )
            raise AdminAuthorizationError()
        return principal

    setattr(dependency, ADMIN_REQUIRED_ROLE_ATTR, required)
    return dependency
