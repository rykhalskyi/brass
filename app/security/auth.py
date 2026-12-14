"""Request authentication (D-13).

Validates the shared/per-client bearer token and, when enabled, maps trusted
Open WebUI forwarded identity headers into a ``UserContext``.
"""

import secrets
from collections.abc import Mapping
from dataclasses import dataclass

from fastapi import Request

from ..config import Settings
from .context import UserContext


class AuthenticationError(Exception):
    def __init__(self, message: str = "unauthorized", status_code: int = 401) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None


def _parse_tokens(settings: Settings) -> dict[str, str]:
    tokens: dict[str, str] = {}
    if settings.brass_api_token:
        tokens[settings.brass_api_token] = "default"
    if settings.brass_api_tokens:
        for entry in settings.brass_api_tokens.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if ":" not in entry:
                raise ValueError("BRASS_API_TOKENS entries must be client_id:token")
            client_id, token = entry.split(":", 1)
            client_id = client_id.strip()
            token = token.strip()
            if not client_id or not token:
                raise ValueError("BRASS_API_TOKENS entries must be client_id:token")
            tokens[token] = client_id
    return tokens


@dataclass(frozen=True)
class Authenticator:
    enabled: bool
    tokens: dict[str, str]
    trust_forwarded_identity: bool

    @classmethod
    def from_settings(cls, settings: Settings) -> "Authenticator":
        if not settings.brass_auth_enabled:
            return cls(enabled=False, tokens={}, trust_forwarded_identity=False)
        tokens = _parse_tokens(settings)
        if not tokens:
            raise ValueError(
                "BRASS_AUTH_ENABLED requires BRASS_API_TOKEN or BRASS_API_TOKENS"
            )
        return cls(
            enabled=True,
            tokens=tokens,
            trust_forwarded_identity=settings.brass_trust_forwarded_identity,
        )

    @classmethod
    def disabled(cls) -> "Authenticator":
        return cls(enabled=False, tokens={}, trust_forwarded_identity=False)

    def authenticate(self, headers: Mapping[str, str]) -> UserContext:
        if not self.enabled:
            return UserContext(auth_method="disabled")

        normalized = {key.lower(): value for key, value in headers.items()}
        header = normalized.get("authorization", "").strip()
        scheme, _, token = header.partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            raise AuthenticationError("missing bearer token")

        service_id: str | None = None
        token_bytes = token.encode("utf-8")
        for candidate, client_id in self.tokens.items():
            if secrets.compare_digest(token_bytes, candidate.encode("utf-8")):
                service_id = client_id
        if service_id is None:
            raise AuthenticationError("invalid bearer token")

        if self.trust_forwarded_identity:
            user_id = (normalized.get("x-openwebui-user-id") or "").strip()
            if user_id:
                return UserContext(
                    user_id=user_id,
                    email=(normalized.get("x-openwebui-user-email") or "").strip() or None,
                    name=(normalized.get("x-openwebui-user-name") or "").strip() or None,
                    role=(normalized.get("x-openwebui-user-role") or "").strip() or None,
                    service_id=service_id,
                    auth_method="forwarded",
                )

        return UserContext(service_id=service_id, auth_method="bearer")


def build_authenticator(settings: Settings) -> Authenticator:
    return Authenticator.from_settings(settings)


async def require_user(request: Request) -> UserContext:
    authenticator = getattr(request.app.state, "authenticator", None)
    if authenticator is None:
        authenticator = Authenticator.disabled()
    return authenticator.authenticate(request.headers)
