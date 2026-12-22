"""Reusable workflow script registry (config/scripts/*.yaml)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, field_validator

from ..persistence.registry import valid_id


class ScriptDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str = ""
    description: str = ""
    enabled: bool = True
    version: int = 1
    shell: Literal["/bin/sh", "/bin/bash", "sh", "bash"] = "/bin/sh"
    body: str
    timeout_seconds: int | None = None

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not valid_id(value):
            raise ValueError(
                "script id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
            )
        return value

    @field_validator("body")
    @classmethod
    def _validate_body(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("script body must not be empty")
        return value

    @field_validator("timeout_seconds")
    @classmethod
    def _validate_timeout(cls, value: int | None) -> int | None:
        if value is not None and not (1 <= value <= 600):
            raise ValueError("script timeout_seconds must be between 1 and 600")
        return value


class ScriptRegistry:
    def __init__(
        self, scripts: list[ScriptDefinition], *, include_disabled: bool = False
    ) -> None:
        selected = scripts if include_disabled else [s for s in scripts if s.enabled]
        self._scripts = {script.id: script for script in selected}

    @classmethod
    def from_definitions(
        cls,
        scripts: list[ScriptDefinition],
        *,
        include_disabled: bool = False,
    ) -> ScriptRegistry:
        ids = [script.id for script in scripts]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate script ids")
        return cls(scripts, include_disabled=include_disabled)

    @classmethod
    def load_directory(
        cls, directory: Path, *, include_disabled: bool = False
    ) -> ScriptRegistry:
        path = Path(directory)
        if not path.exists():
            return cls([])
        scripts: list[ScriptDefinition] = []
        for file in sorted(path.glob("*.yaml")):
            data = yaml.safe_load(file.read_text()) or {}
            if isinstance(data, dict):
                data = {key: value for key, value in data.items() if key != "labels"}
            try:
                scripts.append(ScriptDefinition.model_validate(data))
            except ValueError as exc:
                raise ValueError(f"{file}: invalid script definition: {exc}") from exc
        return cls.from_definitions(scripts, include_disabled=include_disabled)

    def get(self, script_id: str) -> ScriptDefinition | None:
        return self._scripts.get(script_id)

    def all(self) -> list[ScriptDefinition]:
        return list(self._scripts.values())

    def __len__(self) -> int:
        return len(self._scripts)
