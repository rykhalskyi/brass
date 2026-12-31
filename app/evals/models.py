"""Schemas for evaluation definitions, cases, targets and results."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class EvalProjectSource(BaseModel):
    """Where an eval project's cases/fixtures live."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["local", "repo"] = "local"
    path: str | None = None
    repo: str | None = None
    ref: str | None = None

    @model_validator(mode="after")
    def _validate_source(self) -> EvalProjectSource:
        if self.source == "local":
            if not self.path or not self.path.strip():
                raise ValueError("project.path is required when project.source='local'")
        else:
            if not self.repo or not self.repo.strip():
                raise ValueError("project.repo is required when project.source='repo'")
            if not self.ref or not self.ref.strip():
                raise ValueError(
                    "project.ref is required when project.source='repo' (pin a commit/tag)"
                )
        return self


class EvalTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["agent", "workflow"]
    ref: str = Field(min_length=1)


class EvalWorkspace(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["none", "repo"] = "none"
    repo: str | None = None
    commit: str | None = None
    prepare_commands: list[str] = Field(default_factory=list)


class EvalInputConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    adapter: Literal["auto", "agent_messages", "workflow_task"] = "auto"
    context: str | None = None


class HiddenTestFile(BaseModel):
    """A hidden test/asset copied from the eval project into the clean checkout."""

    model_config = ConfigDict(extra="forbid")

    src: str = Field(min_length=1)
    dest: str | None = None


class EvalCase(BaseModel):
    """One reproducible task/case in an eval dataset."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    language: str = ""
    difficulty: Literal["easy", "medium", "hard"] = "medium"
    split: Literal["train", "holdout"] = "train"
    prompt: str | None = None
    messages: list[dict[str, Any]] | None = None
    input: dict[str, Any] = Field(default_factory=dict)
    repo: str | None = None
    commit: str | None = None
    capsule: str | None = None
    hidden_tests: list[HiddenTestFile] = Field(default_factory=list)
    test_commands: list[str] = Field(default_factory=list)
    preflight_commands: list[str] = Field(default_factory=list)
    expect_preflight_failure: bool = True
    expected: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    unscored: bool = False
    timeout_seconds: int | None = Field(default=None, ge=1)

    @field_validator("hidden_tests", mode="before")
    @classmethod
    def _coerce_hidden_tests(cls, value: Any) -> Any:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("hidden_tests must be a list")
        items: list[Any] = []
        for item in value:
            items.append({"src": item} if isinstance(item, str) else item)
        return items

    @model_validator(mode="after")
    def _validate_input(self) -> EvalCase:
        if (
            self.prompt is None
            and not self.messages
            and not self.input
        ):
            raise ValueError(
                f"case {self.id!r} must define prompt, messages, or input"
            )
        if self.messages is not None:
            for index, message in enumerate(self.messages):
                if not isinstance(message, dict) or "role" not in message:
                    raise ValueError(
                        f"case {self.id!r} message {index} must be an object with role"
                    )
        return self


class EvalScorerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: str = Field(min_length=1)
    config: dict[str, Any] = Field(default_factory=dict)


class EvalOverrides(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str | None = None
    prompt_label: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class EvalDefinition(BaseModel):
    """Declarative eval definition selecting target, cases and scorers."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    kind: Literal["eval"] = "eval"
    project: EvalProjectSource
    target: EvalTarget
    dataset: str = Field(min_length=1)
    workspace: EvalWorkspace = Field(default_factory=EvalWorkspace)
    input: EvalInputConfig = Field(default_factory=EvalInputConfig)
    scorers: list[EvalScorerSpec] = Field(min_length=1)
    repeats: int = Field(default=1, ge=1, le=100)
    overrides: EvalOverrides = Field(default_factory=EvalOverrides)
    timeout_seconds: int = Field(default=300, ge=1)


@dataclass
class PreflightCommandResult:
    command: str
    exit_code: int | None
    passed: bool
    output: str = ""
    error: str | None = None


@dataclass
class PreflightResult:
    passed: bool
    detail: str = ""
    commands: list[PreflightCommandResult] = field(default_factory=list)


class TargetRequest:
    """Input passed to a target adapter (agent or workflow)."""

    def __init__(
        self,
        *,
        target: EvalTarget,
        case: EvalCase,
        definition: EvalDefinition,
        project_dir: Path,
        project_root: Path,
        workspace: Path | None,
        messages: list[dict[str, Any]],
        context: Any = None,
        overrides: EvalOverrides,
        repeat_index: int = 0,
        timeout_seconds: int = 300,
        partial_result: TargetResult | None = None,
    ) -> None:
        self.target = target
        self.case = case
        self.definition = definition
        self.project_dir = project_dir
        self.project_root = project_root
        self.workspace = workspace
        self.messages = messages
        self.context = context
        self.overrides = overrides
        self.repeat_index = repeat_index
        self.timeout_seconds = timeout_seconds
        self.partial_result = partial_result


class TargetResult(BaseModel):
    """What a target execution produced, before deterministic scoring."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "failed", "timeout", "error"] = "ok"
    output: str = ""
    structured: dict[str, Any] | None = None
    diff: str | None = None
    changed_files: list[str] = Field(default_factory=list)
    tests_passed: bool | None = None
    test_output: str | None = None
    artifacts: dict[str, Any] = Field(default_factory=dict)
    usage: dict[str, Any] = Field(default_factory=dict)
    trace_id: str | None = None
    trace_url: str | None = None
    error: str | None = None
    failure_stage: str | None = None


class ScorerResult(BaseModel):
    name: str
    passed: bool
    score: float = Field(ge=0.0, le=1.0)
    failure_kind: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    skipped: bool = False


class AttemptResult(BaseModel):
    run_id: str
    eval_id: str
    case_id: str
    language: str = ""
    difficulty: str = "medium"
    split: str = "train"
    target_type: str
    target_ref: str
    model: str | None = None
    prompt_label: str | None = None
    repeat_index: int = 0
    unscored: bool = False
    status: str = "completed"
    passed: bool = False
    failure_stage: str | None = None
    started_at: datetime
    finished_at: datetime
    duration_seconds: float
    preflight: dict[str, Any] | None = None
    target: TargetResult = Field(default_factory=TargetResult)
    scores: dict[str, ScorerResult] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)


class EvalRun(BaseModel):
    run_id: str
    eval_id: str
    definition_path: str | None = None
    dataset: str = ""
    target_type: str = ""
    target_ref: str = ""
    started_at: datetime
    finished_at: datetime
    duration_seconds: float
    attempts: list[AttemptResult] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class EvalConfigError(ValueError):
    """Invalid eval definition/project/case configuration."""


class EvalTargetError(RuntimeError):
    """Target execution failed before/while producing a result."""
