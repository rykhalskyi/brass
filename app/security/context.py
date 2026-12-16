from dataclasses import dataclass
from typing import Any
from urllib.parse import quote


@dataclass(frozen=True)
class UserContext:
    """Authenticated caller for one request (D-13 / D-28)."""

    user_id: str | None = None
    email: str | None = None
    name: str | None = None
    role: str | None = None
    service_id: str | None = None
    auth_method: str = "anonymous"

    @property
    def is_authenticated(self) -> bool:
        return bool(self.user_id or self.service_id)

    @property
    def actor(self) -> str:
        if self.user_id:
            return f"user:{self.user_id}"
        if self.service_id:
            return f"service:{self.service_id}"
        return "anonymous"

    def to_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "email": self.email,
            "name": self.name,
            "role": self.role,
            "service_id": self.service_id,
            "auth_method": self.auth_method,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "UserContext":
        data = data or {}
        return cls(
            user_id=data.get("user_id"),
            email=data.get("email"),
            name=data.get("name"),
            role=data.get("role"),
            service_id=data.get("service_id"),
            auth_method=data.get("auth_method", "anonymous"),
        )


def thread_id_for(user: UserContext, conversation_id: str) -> str:
    """Actor-scoped checkpoint/trace key so users cannot share a thread id."""
    return f"{quote(user.actor, safe='')}:{quote(conversation_id, safe='')}"
