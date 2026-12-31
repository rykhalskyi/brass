"""Eval definition loading, validation and project source resolution."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .models import (
    EvalCase,
    EvalConfigError,
    EvalDefinition,
    EvalProjectSource,
)


@dataclass(frozen=True)
class LoadedDataset:
    cases: list[EvalCase]
    fragment: str | None = None


def load_definition(path: str | Path) -> EvalDefinition:
    definition_path = Path(path)
    if not definition_path.is_file():
        raise EvalConfigError(f"eval definition not found: {definition_path}")
    try:
        payload = yaml.safe_load(definition_path.read_text()) or {}
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise EvalConfigError(f"invalid YAML in {definition_path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise EvalConfigError(f"eval definition {definition_path} must be a mapping")
    try:
        return EvalDefinition.model_validate(payload)
    except Exception as exc:  # pydantic ValidationError
        raise EvalConfigError(f"invalid eval definition {definition_path}: {exc}") from exc


def split_dataset_reference(value: str) -> tuple[str, str | None]:
    if "#" not in value:
        return value, None
    path, raw_fragment = value.split("#", 1)
    path = path.strip()
    fragment: str | None = raw_fragment.strip() or None
    if not path:
        raise EvalConfigError("dataset path must not be empty")
    return path, fragment


def resolve_local_project(source: EvalProjectSource, project_root: Path) -> Path:
    if source.source != "local":
        raise EvalConfigError("resolve_local_project called for non-local source")
    assert source.path is not None
    candidate = _resolve_under_root(project_root, source.path)
    if not candidate.is_dir():
        raise EvalConfigError(f"eval project path is not a directory: {candidate}")
    return candidate


def _resolve_under_root(root: Path, relative: str) -> Path:
    raw = Path(relative)
    if raw.is_absolute():
        raise EvalConfigError(f"expected a relative path, got absolute path: {relative!r}")
    root_resolved = root.resolve()
    candidate = (root_resolved / raw).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise EvalConfigError(f"path escapes project root: {relative!r}") from exc
    return candidate


def resolve_asset_path(
    relative: str,
    *,
    project_dir: Path,
    project_root: Path,
) -> Path:
    """Resolve an asset relative to the eval project, falling back to Brass root."""

    last_error: Exception | None = None
    for root in (project_dir, project_root):
        try:
            candidate = _resolve_under_root(root, relative)
        except EvalConfigError as exc:
            last_error = exc
            continue
        if candidate.exists():
            return candidate
        last_error = EvalConfigError(f"eval asset not found: {relative!r} (under {root})")
    if last_error is not None:
        raise last_error
    raise EvalConfigError(f"eval asset not found: {relative!r}")


def load_dataset(
    definition: EvalDefinition,
    *,
    project_dir: Path,
    project_root: Path,
) -> LoadedDataset:
    dataset_ref, fragment = split_dataset_reference(definition.dataset)
    dataset_path = resolve_asset_path(
        dataset_ref, project_dir=project_dir, project_root=project_root
    )
    if not dataset_path.is_file():
        raise EvalConfigError(f"eval dataset is not a file: {dataset_path}")
    try:
        payload = yaml.safe_load(dataset_path.read_text()) or []
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise EvalConfigError(f"invalid YAML in dataset {dataset_path}: {exc}") from exc
    if isinstance(payload, dict):
        payload = payload.get("cases", [])
    if not isinstance(payload, list):
        raise EvalConfigError(f"eval dataset {dataset_path} must contain a list of cases")
    cases: list[EvalCase] = []
    seen: set[str] = set()
    for index, raw in enumerate(payload):
        if not isinstance(raw, dict):
            raise EvalConfigError(
                f"dataset {dataset_path} case #{index} must be a mapping"
            )
        try:
            case = EvalCase.model_validate(raw)
        except Exception as exc:
            raise EvalConfigError(
                f"invalid case #{index} in {dataset_path}: {exc}"
            ) from exc
        if case.id in seen:
            raise EvalConfigError(f"duplicate case id {case.id!r} in {dataset_path}")
        seen.add(case.id)
        cases.append(case)
    if fragment is not None:
        matches = [case for case in cases if case.id == fragment]
        if not matches:
            raise EvalConfigError(
                f"dataset {dataset_path} has no case with id {fragment!r}"
            )
        cases = matches
    if not cases:
        raise EvalConfigError(f"eval dataset {dataset_path} has no cases")
    return LoadedDataset(cases=cases, fragment=fragment)


def validate_definition(
    definition: EvalDefinition,
    *,
    project_dir: Path,
    project_root: Path,
    strict_config: bool = True,
    agents_dir: Path | None = None,
    workflows_dir: Path | None = None,
) -> list[EvalCase]:
    """Validate definition references and fixtures fail-closed."""

    if (
        strict_config
        and agents_dir is not None
        and definition.target.type == "agent"
    ):
        from ..agents.registry import AgentRegistry

        try:
            registry = AgentRegistry.load(agents_dir)
        except Exception as exc:
            raise EvalConfigError(
                f"could not load agent registry from {agents_dir}: {exc}"
            ) from exc
        if registry.get(definition.target.ref) is None:
            raise EvalConfigError(
                f"unknown agent target {definition.target.ref!r} in {agents_dir}"
            )
    if (
        strict_config
        and workflows_dir is not None
        and definition.target.type == "workflow"
    ):
        from ..orchestration.workflows import WorkflowCard

        found = False
        for path in sorted(workflows_dir.glob("*.yaml")):
            try:
                data = yaml.safe_load(path.read_text()) or {}
            except (UnicodeDecodeError, yaml.YAMLError) as exc:
                raise EvalConfigError(
                    f"invalid workflow YAML {path}: {exc}"
                ) from exc
            if not isinstance(data, dict):
                continue
            if "nodes" not in data or data.get("kind") != "workflow":
                continue
            if "labels" in data:
                data = {key: value for key, value in data.items() if key != "labels"}
            try:
                card = WorkflowCard.model_validate(data)
            except Exception as exc:
                raise EvalConfigError(
                    f"invalid workflow card {path}: {exc}"
                ) from exc
            if card.id == definition.target.ref:
                found = True
                break
        if not found:
            raise EvalConfigError(
                f"unknown workflow target {definition.target.ref!r} in {workflows_dir}"
            )

    if definition.input.adapter == "agent_messages" and definition.target.type != "agent":
        raise EvalConfigError(
            "input.adapter='agent_messages' requires target.type='agent'"
        )
    if definition.input.adapter == "workflow_task" and definition.target.type != "workflow":
        raise EvalConfigError(
            "input.adapter='workflow_task' requires target.type='workflow'"
        )

    dataset = load_dataset(
        definition, project_dir=project_dir, project_root=project_root
    )

    # Import lazily to keep config/scorers dependencies one-way at validation time.
    from .scorers import available_scorers

    known_scorers = available_scorers()
    for scorer in definition.scorers:
        if scorer.profile not in known_scorers:
            raise EvalConfigError(
                f"unknown scorer profile {scorer.profile!r}; "
                f"available: {', '.join(sorted(known_scorers))}"
            )

    for case in dataset.cases:
        for scorer in definition.scorers:
            if scorer.profile in {"root_cause_v1", "evidence_validity"}:
                capsule_ref = (
                    scorer.config.get("capsule")
                    or case.capsule
                    or case.expected.get("capsule")
                )
                if not capsule_ref or not isinstance(capsule_ref, str):
                    raise EvalConfigError(
                        f"case {case.id!r}: scorer {scorer.profile!r} requires a capsule fixture"
                    )
                if strict_config:
                    capsule_path = resolve_asset_path(
                        capsule_ref,
                        project_dir=project_dir,
                        project_root=project_root,
                    )
                    if not capsule_path.is_file():
                        raise EvalConfigError(
                            f"case {case.id!r}: capsule fixture is not a file: {capsule_path}"
                        )
            if scorer.profile == "hidden_tests":
                if definition.workspace.mode != "repo":
                    raise EvalConfigError(
                        f"case {case.id!r}: hidden_tests scorer requires workspace.mode='repo'"
                    )
                if not (
                    scorer.config.get("test_commands") or case.test_commands
                ):
                    raise EvalConfigError(
                        f"case {case.id!r}: hidden_tests scorer requires test_commands"
                    )
            if scorer.profile == "patch_scope":
                allowed = (
                    scorer.config.get("allowed_files")
                    or case.expected.get("allowed_files")
                    or case.expected.get("files")
                )
                if not allowed:
                    raise EvalConfigError(
                        f"case {case.id!r}: patch_scope scorer requires allowed_files"
                    )
        if definition.workspace.mode == "repo":
            repo_ref = definition.workspace.repo or case.repo
            if not repo_ref:
                raise EvalConfigError(
                    f"case {case.id!r}: workspace.mode='repo' requires workspace.repo or case.repo"
                )
            if not strict_config:
                continue

            if _contains_case_template(repo_ref):
                resolved_repo = _render_case_template(repo_ref, case)
                if not isinstance(resolved_repo, str) or not resolved_repo:
                    raise EvalConfigError(
                        f"case {case.id!r}: workspace repo template did not resolve"
                    )
                repo_ref = resolved_repo
            repo_path = resolve_asset_path(
                repo_ref, project_dir=project_dir, project_root=project_root
            )
            if not repo_path.is_dir():
                raise EvalConfigError(
                    f"case {case.id!r}: fixture repo is not a directory: {repo_path}"
                )
            commit_ref = resolve_case_commit(definition, case)
            if commit_ref and strict_config:
                if not (repo_path / ".git").exists():
                    raise EvalConfigError(
                        f"case {case.id!r}: commit={commit_ref!r} requires a git fixture repo"
                    )
        for hidden in case.hidden_tests:
            if not strict_config:
                continue
            try:
                resolve_asset_path(
                    hidden.src, project_dir=project_dir, project_root=project_root
                )
            except EvalConfigError as exc:
                raise EvalConfigError(
                    f"case {case.id!r}: hidden test missing: {exc}"
                ) from exc
        if case.capsule and strict_config:
            try:
                capsule_path = resolve_asset_path(
                    case.capsule, project_dir=project_dir, project_root=project_root
                )
            except EvalConfigError as exc:
                raise EvalConfigError(
                    f"case {case.id!r}: capsule fixture missing: {exc}"
                ) from exc
            if not capsule_path.is_file():
                raise EvalConfigError(
                    f"case {case.id!r}: capsule fixture is not a file: {capsule_path}"
                )
    return dataset.cases


def _contains_case_template(value: str) -> bool:
    return "$case." in value


def _render_case_template(value: str, case: EvalCase) -> Any:
    if not value.startswith("$case."):
        return value
    field_path = value[len("$case.") :]
    current: Any = case
    for part in field_path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        else:
            current = getattr(current, part, None)
        if current is None:
            return None
    return current


def prepare_project(
    definition: EvalDefinition,
    *,
    project_root: Path,
    work_dir: Path,
    project_dir: Path | None = None,
) -> Path:
    """Resolve or checkout the eval project into a local directory."""

    source = definition.project
    if source.source == "local":
        if project_dir is not None:
            return project_dir
        return resolve_local_project(source, project_root)

    assert source.repo is not None and source.ref is not None
    destination = work_dir / "eval-project"
    if destination.exists():
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    env = {"GIT_TERMINAL_PROMPT": "0"}
    import os

    env = {**os.environ, **env}
    try:
        subprocess.run(
            ["git", "clone", "--quiet", "--no-checkout", source.repo, str(destination)],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
        subprocess.run(
            ["git", "-C", str(destination), "checkout", "--quiet", "--detach", source.ref],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        detail = ""
        if isinstance(exc, subprocess.CalledProcessError):
            detail = f": {exc.stderr.strip() or exc.stdout.strip()}"
        raise EvalConfigError(f"failed to prepare eval project repo: {exc}{detail}") from exc
    if source.path:
        project_path = _resolve_under_root(destination, source.path)
    else:
        project_path = destination
    if not project_path.is_dir():
        raise EvalConfigError(f"eval project path does not exist: {project_path}")
    return project_path


def resolve_case_commit(
    definition: EvalDefinition,
    case: EvalCase,
) -> str | None:
    commit_ref = definition.workspace.commit or case.commit
    if not commit_ref:
        return None
    resolved = _render_case_template(commit_ref, case)
    if resolved is None:
        return None
    if not isinstance(resolved, str) or not resolved.strip():
        raise EvalConfigError(
            f"case {case.id!r}: workspace commit template did not resolve"
        )
    return resolved


def resolve_case_workspace_repo(
    definition: EvalDefinition,
    case: EvalCase,
    *,
    project_dir: Path,
    project_root: Path,
) -> Path | None:
    if definition.workspace.mode != "repo":
        return None
    repo_ref = definition.workspace.repo or case.repo
    if not repo_ref:
        raise EvalConfigError(
            f"case {case.id!r}: workspace.mode='repo' requires workspace.repo or case.repo"
        )
    resolved = _render_case_template(repo_ref, case)
    if not isinstance(resolved, str) or not resolved:
        raise EvalConfigError(
            f"case {case.id!r}: workspace repo template did not resolve"
        )
    path = resolve_asset_path(
        resolved, project_dir=project_dir, project_root=project_root
    )
    if not path.is_dir():
        raise EvalConfigError(
            f"case {case.id!r}: fixture repo is not a directory: {path}"
        )
    return path
