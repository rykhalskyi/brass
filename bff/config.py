"""Local account loading and brass-web settings (D-56)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, field_validator

Role = Literal["user", "viewer", "operator", "admin"]
_ADMIN_ROLE_RANK = {"viewer": 0, "operator": 1, "admin": 2}


class AccountConfigError(ValueError):
    pass


class Account(BaseModel):
    username: str
    password_hash: str
    role: Role
    display_name: str
    admin_token: str = ""

    @field_validator("username")
    @classmethod
    def _valid_username(cls, value: str) -> str:
        if (
            not value
            or len(value) > 64
            or not all(char.isalnum() or char in "._-" for char in value)
        ):
            raise ValueError("invalid account username")
        return value

    @property
    def is_admin_role(self) -> bool:
        return self.role in _ADMIN_ROLE_RANK

    @property
    def actor(self) -> str:
        if not self.is_admin_role:
            return f"user:{self.username}"
        return f"admin:{self.username}"


def parse_admin_tokens(raw: str) -> dict[tuple[str, str], str]:
    tokens: dict[tuple[str, str], str] = {}
    for index, raw_entry in enumerate(raw.split(","), start=1):
        entry = raw_entry.strip()
        if not entry:
            continue
        parts = entry.split(":", 2)
        if len(parts) != 3:
            raise AccountConfigError(
                f"BRASS_WEB_ADMIN_TOKENS entry {index} must be principal_id:role:token"
            )
        principal_id, role, token = (part.strip() for part in parts)
        if not principal_id or not token or role not in _ADMIN_ROLE_RANK:
            raise AccountConfigError(
                f"BRASS_WEB_ADMIN_TOKENS entry {index} must be principal_id:role:token"
            )
        key = (principal_id, role)
        if key in tokens:
            raise AccountConfigError(
                f"BRASS_WEB_ADMIN_TOKENS duplicates principal {principal_id!r}"
            )
        tokens[key] = token
    return tokens


def load_accounts(
    *,
    accounts_file: Path | None,
    raw_accounts: str,
    admin_tokens_raw: str,
) -> list[Account]:
    if accounts_file is not None:
        try:
            text = accounts_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise AccountConfigError(f"could not read accounts file: {exc}") from exc
        try:
            data = yaml.safe_load(text) if accounts_file.suffix != ".json" else json.loads(text)
        except (yaml.YAMLError, json.JSONDecodeError) as exc:
            raise AccountConfigError("accounts file is not valid YAML/JSON") from exc
    elif raw_accounts.strip():
        try:
            data = json.loads(raw_accounts)
        except json.JSONDecodeError as exc:
            raise AccountConfigError("BRASS_WEB_ACCOUNTS is not valid JSON") from exc
    else:
        raise AccountConfigError("no brass-web accounts configured")

    raw_items = data.get("accounts") if isinstance(data, dict) else data
    if not isinstance(raw_items, list) or not raw_items:
        raise AccountConfigError("accounts configuration must contain a non-empty list")

    token_map = parse_admin_tokens(admin_tokens_raw)
    accounts: list[Account] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            raise AccountConfigError("each account must be a mapping")
        try:
            account = Account.model_validate(item)
        except Exception as exc:
            raise AccountConfigError(f"invalid account entry: {exc}") from exc
        if account.username in seen:
            raise AccountConfigError(f"duplicate account username {account.username!r}")
        seen.add(account.username)
        admin_token = ""
        if account.is_admin_role:
            admin_token = token_map.get((account.username, account.role), "")
            if not admin_token:
                raise AccountConfigError(
                    "account "
                    f"{account.username!r} ({account.role}) has no matching "
                    "BRASS_WEB_ADMIN_TOKENS entry"
                )
        accounts.append(account.model_copy(update={"admin_token": admin_token}))
    return accounts


@dataclass(frozen=True)
class WebSettings:
    backend_url: str = "http://localhost:8000"
    accounts_file: Path | None = None
    accounts_raw: str = ""
    admin_tokens: str = ""
    chat_token: str = ""
    forward_identity: bool = True
    cookie_secure: bool = True
    cookie_name: str = "brass_web_session"
    csrf_header: str = "X-Brass-CSRF"
    session_ttl_seconds: int = 8 * 60 * 60
    static_dir: Path | None = None
    http_transport: Any = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> WebSettings:
        accounts_file_raw = os.environ.get("BRASS_WEB_ACCOUNTS_FILE", "").strip()
        static_dir_raw = os.environ.get("BRASS_WEB_STATIC_DIR", "").strip()
        return cls(
            backend_url=os.environ.get("BRASS_WEB_BACKEND_URL", "http://localhost:8000").rstrip(
                "/"
            ),
            accounts_file=Path(accounts_file_raw) if accounts_file_raw else None,
            accounts_raw=os.environ.get("BRASS_WEB_ACCOUNTS", ""),
            admin_tokens=os.environ.get("BRASS_WEB_ADMIN_TOKENS", ""),
            chat_token=os.environ.get("BRASS_WEB_CHAT_TOKEN", ""),
            forward_identity=_bool_env("BRASS_WEB_FORWARD_IDENTITY", default=True),
            cookie_secure=_bool_env("BRASS_WEB_COOKIE_SECURE", default=True),
            session_ttl_seconds=int(os.environ.get("BRASS_WEB_SESSION_TTL_SECONDS", "28800")),
            static_dir=Path(static_dir_raw) if static_dir_raw else None,
        )


def _bool_env(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}
