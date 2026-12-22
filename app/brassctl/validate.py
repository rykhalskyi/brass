"""Offline validation for brassctl (reusing Brass's shared validation rules)."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from ..api.admin_models import AdminValidationError
from ..config import Settings
from ..persistence.registry import RegistryKind, RegistryRecord
from ..security.policy import SecurityPolicy
from ..services.prompts import PromptRegistry
from ..services.registry_runtime import build_core_snapshot, collect_yaml_records
from ..services.registry_validation import (
    ENABLED_KINDS,
    FIXED_CONFIG_KINDS,
    valid_id,
    validate_candidate_records,
    validate_payload_local,
    validation_detail,
)
from ..services.sandbox import SandboxConfig


@dataclass(frozen=True)
class ValidatedDocument:
    kind: RegistryKind
    id: str
    spec: dict[str, Any]
    enabled: bool | None
    raw_payload: dict[str, Any]
    labels: dict[str, str] | None = None


def load_document(path: Path) -> dict[str, Any]:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AdminValidationError(f"could not read file: {exc}") from exc
    try:
        if path.suffix.lower() == ".json":
            data = json.loads(text)
        else:
            data = yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise AdminValidationError(f"invalid YAML/JSON document: {type(exc).__name__}") from exc
    if not isinstance(data, dict):
        raise AdminValidationError("document must be a JSON/YAML mapping")
    return data


def _unwrap_record_document(kind: RegistryKind, raw: dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw.get("spec"), dict) and {"kind", "id", "spec", "version"} <= raw.keys():
        if raw.get("kind") != kind.value:
            raise AdminValidationError("record kind does not match requested kind")
        if kind in FIXED_CONFIG_KINDS and raw.get("id") not in {None, "default"}:
            raise AdminValidationError("body id does not match path id")
        spec = copy.deepcopy(raw["spec"])
        if kind not in FIXED_CONFIG_KINDS and "id" not in spec:
            spec["id"] = raw["id"]
        if "labels" in raw:
            spec["labels"] = copy.deepcopy(raw["labels"])
        return spec
    return raw


def extract_record_id(kind: RegistryKind, payload: dict[str, Any]) -> str:
    if kind in FIXED_CONFIG_KINDS:
        if "id" in payload and payload["id"] != "default":
            raise AdminValidationError("body id does not match path id")
        return "default"
    record_id = payload.get("id")
    if not valid_id(record_id):
        raise AdminValidationError("id must be a valid slug")
    return str(record_id)


def validate_document(kind: RegistryKind, raw_payload: dict[str, Any]) -> ValidatedDocument:
    payload = _unwrap_record_document(kind, raw_payload)
    record_id = extract_record_id(kind, payload)
    spec, enabled, labels = validate_payload_local(kind, payload, record_id=record_id)
    return ValidatedDocument(
        kind=kind,
        id=record_id,
        spec=spec,
        enabled=enabled,
        raw_payload=copy.deepcopy(payload),
        labels=labels,
    )


def validate_file(kind: RegistryKind, path: Path) -> ValidatedDocument:
    return validate_document(kind, load_document(path))


def validate_files(
    kind: RegistryKind,
    paths: list[Path],
    *,
    config_dir: Path | None = None,
) -> list[ValidatedDocument]:
    documents = [validate_file(kind, path) for path in paths]
    if config_dir is not None:
        _validate_with_config_dir(documents, config_dir)
    return documents


def _snapshot_error_detail(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return f"could not load config snapshot: {validation_detail(exc)}"
    if isinstance(exc, OSError):
        filename = getattr(exc, "filename", None)
        suffix = f" ({filename})" if filename else ""
        return f"could not load config snapshot: {type(exc).__name__}{suffix}"
    return f"could not load config snapshot: {type(exc).__name__}"


def _validate_with_config_dir(
    documents: list[ValidatedDocument],
    config_dir: Path,
) -> None:
    directory = Path(config_dir)
    if not directory.is_dir():
        raise AdminValidationError("config directory does not exist")
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        config_dir=directory,
        security_policy_file=directory / "security.yaml",
        agents_dir=directory / "agents",
        workflows_dir=directory / "workflows",
        prompts_dir=directory / "prompts",
        scripts_dir=directory / "scripts",
        registries_dir=directory / "registries",
        sandbox_config_file=directory / "sandbox.yaml",
    )
    try:
        snapshot_records = collect_yaml_records(settings)
        base_sandbox_config = SandboxConfig.load(settings.sandbox_config_file)
        base_security_policy = SecurityPolicy.load(settings.security_policy_file)
        base_prompts = PromptRegistry.load_directory(settings.prompts_dir)
    except Exception as exc:
        raise AdminValidationError(_snapshot_error_detail(exc)) from exc
    candidate = {(record.kind, record.id): record for record in snapshot_records}
    for document in documents:
        key = (document.kind, document.id)
        existing = candidate.get(key)
        if existing is not None and "enabled" not in document.raw_payload:
            effective_enabled = existing.enabled
        elif document.enabled is not None:
            effective_enabled = bool(document.enabled)
        else:
            effective_enabled = existing.enabled if existing is not None else True
        spec = copy.deepcopy(document.spec)
        if document.kind in ENABLED_KINDS:
            spec["enabled"] = effective_enabled
        effective_labels = (
            existing.labels
            if existing is not None and document.labels is None
            else (document.labels or {})
        )
        candidate[key] = RegistryRecord(
            kind=document.kind,
            id=document.id,
            spec=spec,
            enabled=effective_enabled,
            labels=effective_labels,
            version=(existing.version + 1) if existing is not None else 1,
            source="cli_validate",
            updated_by="cli:validate",
        )
    records = list(candidate.values())

    def _build_snapshot(candidate_records: Any) -> object:
        return build_core_snapshot(
            candidate_records,
            base_sandbox_config=base_sandbox_config,
            base_security_policy=base_security_policy,
            base_prompts=base_prompts,
            base_routing_settings=settings.routing,
            default_model=settings.default_model,
            require_profile_records=True,
        )

    validate_candidate_records(
        records,
        base_sandbox_config=base_sandbox_config,
        build_snapshot=_build_snapshot,
    )
