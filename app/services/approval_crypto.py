"""Encrypt approval continuation payloads at rest (PostgreSQL JSONB)."""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

_MARKER = "__brass_encrypted__"


class ContinuationDecryptError(RuntimeError):
    pass


def _fernet_key(database_url: str | None, configured: str | None) -> bytes:
    if configured:
        try:
            Fernet(configured.encode("utf-8"))
            return configured.encode("utf-8")
        except Exception:  # noqa: BLE001 - treat non-Fernet values as raw secrets
            material = configured
    else:
        material = database_url or "brass-approvals-local"
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


class ContinuationCipher:
    def __init__(self, database_url: str | None, configured_key: str | None = None) -> None:
        self._fernet = Fernet(_fernet_key(database_url, configured_key))

    def encrypt(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not payload:
            return {}
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        token = self._fernet.encrypt(raw.encode("utf-8")).decode("ascii")
        return {_MARKER: token}

    def decrypt(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {}
        token = payload.get(_MARKER)
        if not isinstance(token, str):
            # Backwards compatibility for legacy plaintext rows.
            return payload
        try:
            raw = self._fernet.decrypt(token.encode("ascii"))
        except (InvalidToken, ValueError) as exc:
            raise ContinuationDecryptError(
                "approval continuation could not be decrypted"
            ) from exc
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ContinuationDecryptError(
                "approval continuation payload is malformed"
            ) from exc
        if not isinstance(decoded, dict):
            raise ContinuationDecryptError("approval continuation payload is invalid")
        return decoded
