"""Capsule artifact writing/reading helpers and deterministic IDs."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Protocol

from .schema import Capsule, CapsuleRef
from .version import SCHEMA_VERSION

_SAFE_NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def compute_capsule_id(capsule: Capsule) -> str:
    """Derive a stable ID from content excluding capsule_id."""

    payload = capsule.to_dict()
    payload.pop("capsule_id", None)
    digest = hashlib.sha256(canonical_json_bytes(payload)).hexdigest()
    return f"cap_{digest[:20]}"


def deterministic_artifact_bytes(capsule: Capsule) -> bytes:
    """Serialize a capsule to stable, human-readable JSON bytes."""

    text = json.dumps(
        capsule.to_dict(),
        sort_keys=True,
        indent=2,
        ensure_ascii=False,
    )
    return (text + "\n").encode("utf-8")


def make_ref(capsule: Capsule, shadow_path: str | Path, digest: str) -> CapsuleRef:
    return CapsuleRef(
        capsule_id=capsule.capsule_id,
        node_id=capsule.provenance.node_id,
        path=str(shadow_path),
        sha256=digest,
        version=capsule.version,
        task_kind=capsule.task.kind,
        target_ids=[capsule.target.id],
        max_tokens=capsule.budget.max_tokens,
        used_tokens=capsule.budget.used_tokens,
        truncated=capsule.budget.truncated,
        builder=capsule.provenance.builder,
        adapters=list(capsule.provenance.adapters),
    )


def safe_node_id(node_id: str | None) -> str:
    if node_id is None or not node_id.strip():
        return "capsule"
    if ".." in node_id or not _SAFE_NODE_ID_RE.fullmatch(node_id):
        raise ValueError(
            "node_id must contain only letters, digits, '.', '_' or '-' and not '..'"
        )
    return node_id


def default_artifact_path(node_id: str | None = None) -> str:
    workspace = os.environ.get("SANDBOX_WORKDIR", "/workspace").rstrip("/") or "/workspace"
    filename = f"{safe_node_id(node_id)}.json"
    return f"{workspace}/.brass/capsules/{filename}"


def write_artifact(
    capsule: Capsule,
    path: str | Path | None = None,
) -> CapsuleRef:
    """Write the capsule artifact, assign deterministic ID, and return its ref."""

    if not capsule.capsule_id:
        capsule.capsule_id = compute_capsule_id(capsule)
    if path is None:
        path = default_artifact_path(capsule.provenance.node_id)
    payload = deterministic_artifact_bytes(capsule)
    digest = hashlib.sha256(payload).hexdigest()
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return make_ref(capsule, str(path), digest)


def parse_capsule(payload: str | bytes | dict[str, Any]) -> Capsule:
    if isinstance(payload, dict):
        data: Any = payload
    else:
        try:
            data = json.loads(
                payload.decode("utf-8") if isinstance(payload, bytes) else payload
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid capsule artifact JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("capsule artifact must be a JSON object")
    try:
        return Capsule.from_dict(data)
    except ValueError:
        raise
    except (KeyError, TypeError) as exc:
        raise ValueError(f"invalid capsule artifact: {exc}") from exc


def parse_capsule_ref(payload: str | bytes | dict[str, Any]) -> CapsuleRef:
    if isinstance(payload, dict):
        data: Any = payload
    else:
        try:
            data = json.loads(
                payload.decode("utf-8") if isinstance(payload, bytes) else payload
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid capsule ref JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("capsule ref must be a JSON object")
    return CapsuleRef.from_dict(data)


def verify_artifact_payload(payload: bytes, expected_sha256: str | None = None) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError(
            f"capsule artifact digest mismatch: expected {expected_sha256}, got {digest}"
        )
    return digest


def read_artifact(path: str | Path) -> tuple[Capsule, str]:
    """Read and validate an artifact file; returns capsule and digest."""

    payload = Path(path).read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    return parse_capsule(payload), digest


class ArtifactAccessor(Protocol):
    """Pluggable accessor so BC5 can back artifacts with a store/DB."""

    def read(self, path: str, *, expected_sha256: str | None = None) -> Capsule: ...


class FilesystemArtifactAccessor:
    def read(self, path: str, *, expected_sha256: str | None = None) -> Capsule:
        capsule, digest = read_artifact(path)
        if expected_sha256 is not None and digest != expected_sha256:
            raise ValueError(
                f"capsule artifact digest mismatch for {path}: expected "
                f"{expected_sha256}, got {digest}"
            )
        return capsule

    def read_ref(self, ref: CapsuleRef) -> Capsule:
        return self.read(ref.path, expected_sha256=ref.sha256)


class SandboxArtifactAccessor:
    """Async artifact accessor backed by a sandbox session's raw text read."""

    def __init__(self, sandbox: Any) -> None:
        self._sandbox = sandbox

    async def read(
        self, path: str, *, expected_sha256: str | None = None
    ) -> Capsule:
        reader = getattr(self._sandbox, "read_text", None)
        if not callable(reader):
            raise ValueError("sandbox does not support artifact text reads")
        raw = await reader(path)
        payload = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
        verify_artifact_payload(payload, expected_sha256)
        return parse_capsule(payload)

    async def read_ref(self, ref: CapsuleRef) -> Capsule:
        return await self.read(ref.path, expected_sha256=ref.sha256)


# Keep schema version exported for callers constructing artifacts manually.
__all__ = [
    "ArtifactAccessor",
    "FilesystemArtifactAccessor",
    "SCHEMA_VERSION",
    "canonical_json_bytes",
    "compute_capsule_id",
    "default_artifact_path",
    "deterministic_artifact_bytes",
    "SandboxArtifactAccessor",
    "make_ref",
    "parse_capsule",
    "parse_capsule_ref",
    "read_artifact",
    "safe_node_id",
    "verify_artifact_payload",
    "write_artifact",
]
