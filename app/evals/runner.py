"""Fixed lifecycle eval runner: prepare → preflight → target → collect → score → save."""

from __future__ import annotations

import asyncio
import json
import tempfile
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import (
    load_definition,
    prepare_project,
    resolve_case_commit,
    resolve_case_workspace_repo,
    resolve_local_project,
    validate_definition,
)
from .models import (
    AttemptResult,
    EvalCase,
    EvalConfigError,
    EvalDefinition,
    EvalRun,
    EvalTargetError,
    PreflightResult,
    ScorerResult,
    TargetRequest,
    TargetResult,
)
from .results import write_run_results
from .scorers import ScorerContext, get_scorer
from .targets import TargetExecutor
from .workspace import (
    checkout_commit,
    copy_fixture_repo,
    ensure_git_baseline,
    overlay_hidden_tests,
    run_commands,
    workspace_diff,
)

TARGET_TIMEOUT_GRACE_SECONDS = 15


def _now() -> datetime:
    return datetime.now(UTC)


def _elapsed(start: datetime) -> float:
    return max(0.0, (_now() - start).total_seconds())


def _render_case_template(value: Any, case: EvalCase) -> Any:
    if not isinstance(value, str) or not value.startswith("$case."):
        return value
    current: Any = case
    for part in value[len("$case.") :].split("."):
        if isinstance(current, dict):
            current = current.get(part)
        else:
            current = getattr(current, part, None)
        if current is None:
            return None
    return current


class EvalRunner:
    """Run a single declarative eval definition through a fixed lifecycle."""

    def __init__(
        self,
        definition: EvalDefinition | str | Path,
        *,
        executor: TargetExecutor,
        project_root: Path | None = None,
        project_dir: Path | None = None,
        definition_path: Path | None = None,
        strict_config: bool = True,
        agents_dir: Path | None = None,
        workflows_dir: Path | None = None,
    ) -> None:
        if isinstance(definition, (str, Path)):
            definition_path = Path(definition)
            definition = load_definition(definition_path)
        elif definition_path is None:
            definition_path = None
        self.definition = definition
        self.definition_path = definition_path
        self.project_root = (project_root or Path.cwd()).resolve()
        self.project_dir = project_dir.resolve() if project_dir is not None else None
        self.executor = executor
        self.strict_config = strict_config
        self.agents_dir = agents_dir.resolve() if agents_dir is not None else None
        self.workflows_dir = (
            workflows_dir.resolve() if workflows_dir is not None else None
        )

    @contextmanager
    def _project_context(self) -> Iterator[Path]:
        if self.project_dir is not None:
            yield self.project_dir
            return
        if self.definition.project.source == "local":
            yield resolve_local_project(self.definition.project, self.project_root)
            return
        with tempfile.TemporaryDirectory(prefix="brass-eval-project-") as tmp:
            project_dir = prepare_project(
                self.definition,
                project_root=self.project_root,
                work_dir=Path(tmp),
            )
            yield project_dir

    @staticmethod
    def _case_messages(case: EvalCase) -> list[dict[str, Any]]:
        if case.messages:
            return [dict(message) for message in case.messages]
        if isinstance(case.input.get("messages"), list):
            return [dict(message) for message in case.input["messages"]]
        if case.prompt is not None:
            return [{"role": "user", "content": case.prompt}]
        if isinstance(case.input.get("prompt"), str):
            return [{"role": "user", "content": case.input["prompt"]}]
        return [{"role": "user", "content": json.dumps(case.input, sort_keys=True)}]

    def _case_context(self, case: EvalCase) -> Any:
        template = self.definition.input.context
        if template is None:
            return {}
        rendered = _render_case_template(template, case)
        if isinstance(rendered, str) and template.startswith("$case."):
            return rendered
        return rendered

    def _prepare_workspace(
        self,
        definition: EvalDefinition,
        case: EvalCase,
        *,
        repo_path: Path,
        destination: Path,
        timeout_seconds: int,
    ) -> tuple[list[Any], bool, str | None]:
        workspace = copy_fixture_repo(repo_path, destination)
        commit = resolve_case_commit(definition, case)
        if commit is not None:
            try:
                checkout_commit(workspace, commit)
            except ValueError as exc:
                return [], False, str(exc)
        prepare_results = run_commands(
            workspace,
            definition.workspace.prepare_commands,
            timeout_seconds=timeout_seconds,
        )
        prepared_ok = all(item.passed for item in prepare_results)
        ensure_git_baseline(workspace)
        return prepare_results, prepared_ok, None

    def _run_preflight(
        self,
        definition: EvalDefinition,
        case: EvalCase,
        *,
        project_dir: Path,
        repo_path: Path | None,
    ) -> PreflightResult:
        if repo_path is None:
            return PreflightResult(passed=True, detail="no workspace preflight")
        timeout = case.timeout_seconds or definition.timeout_seconds
        with tempfile.TemporaryDirectory(prefix="brass-eval-preflight-") as tmp:
            workspace = Path(tmp) / "repo"
            prepare_results, prepared_ok, prepare_detail = self._prepare_workspace(
                definition,
                case,
                repo_path=repo_path,
                destination=workspace,
                timeout_seconds=timeout,
            )
            if not prepared_ok:
                return PreflightResult(
                    passed=False,
                    detail=prepare_detail or "workspace prepare_commands failed",
                    commands=prepare_results,
                )
            try:
                overlay_hidden_tests(
                    case.hidden_tests,
                    project_dir=project_dir,
                    project_root=self.project_root,
                    workspace=workspace,
                )
            except (OSError, ValueError, EvalConfigError) as exc:
                return PreflightResult(
                    passed=False,
                    detail=f"preflight hidden test setup failed: {exc}",
                )
            commands = case.preflight_commands or case.test_commands
            if not commands:
                return PreflightResult(
                    passed=True,
                    detail="no preflight commands configured",
                    commands=prepare_results,
                )
            results = run_commands(workspace, commands, timeout_seconds=timeout)
            if case.expect_preflight_failure:
                passed = any(not item.passed for item in results)
                detail = (
                    "baseline failure observed as expected"
                    if passed
                    else "baseline unexpectedly passed all preflight commands"
                )
            else:
                passed = all(item.passed for item in results)
                detail = (
                    "baseline preflight commands passed as expected"
                    if passed
                    else "baseline preflight commands failed"
                )
            return PreflightResult(
                passed=passed,
                detail=detail,
                commands=[*prepare_results, *results],
            )

    async def _run_attempt(
        self,
        *,
        run_id: str,
        definition: EvalDefinition,
        case: EvalCase,
        project_dir: Path,
        repo_path: Path | None,
        preflight: PreflightResult | None,
        repeat_index: int,
    ) -> AttemptResult:
        started = _now()
        target = TargetResult()
        scores: dict[str, ScorerResult] = {}
        failure_stage: str | None = None
        status = "completed"
        timeout = case.timeout_seconds or definition.timeout_seconds

        if preflight is not None and not preflight.passed:
            failure_stage = "preflight_failed"
            status = "failed"
            target = TargetResult(
                status="failed",
                error=preflight.detail,
                failure_stage=failure_stage,
            )
        else:
            with tempfile.TemporaryDirectory(prefix="brass-eval-attempt-") as tmp:
                workspace: Path | None = None
                prepare_error: str | None = None
                if repo_path is not None:
                    workspace = Path(tmp) / "repo"
                    _, prepared_ok, prepare_detail = self._prepare_workspace(
                        definition,
                        case,
                        repo_path=repo_path,
                        destination=workspace,
                        timeout_seconds=timeout,
                    )
                    if not prepared_ok:
                        prepare_error = prepare_detail or "workspace prepare_commands failed"
                if prepare_error is not None:
                    failure_stage = "workspace_prepare_failed"
                    status = "failed"
                    target = TargetResult(
                        status="failed",
                        error=prepare_error,
                        failure_stage=failure_stage,
                    )
                else:
                    request = TargetRequest(
                        target=definition.target,
                        case=case,
                        definition=definition,
                        project_dir=project_dir,
                        project_root=self.project_root,
                        workspace=workspace,
                        messages=self._case_messages(case),
                        context=self._case_context(case),
                        overrides=definition.overrides,
                        repeat_index=repeat_index,
                        timeout_seconds=timeout,
                    )
                    timeout_grace = (
                        TARGET_TIMEOUT_GRACE_SECONDS
                        if definition.target.type == "workflow"
                        else 0
                    )
                    try:
                        target = await asyncio.wait_for(
                            self.executor.execute(request),
                            timeout=timeout + timeout_grace,
                        )
                    except TimeoutError:
                        partial = request.partial_result
                        if partial is not None:
                            target = partial.model_copy(
                                update={
                                    "status": "timeout",
                                    "error": partial.error
                                    or f"target timed out after {timeout}s",
                                    "failure_stage": partial.failure_stage
                                    or "target_timeout",
                                }
                            )
                        else:
                            target = TargetResult(
                                status="timeout",
                                error=f"target timed out after {timeout}s",
                                failure_stage="target_timeout",
                            )
                    except EvalTargetError as exc:
                        target = TargetResult(
                            status="error",
                            error=str(exc),
                            failure_stage="target_error",
                        )
                    except Exception as exc:  # noqa: BLE001 - eval records failures
                        target = TargetResult(
                            status="error",
                            error=f"{type(exc).__name__}: {exc}",
                            failure_stage="target_exception",
                        )
                    if workspace is not None:
                        diff = target.diff or workspace_diff(workspace)
                        if diff:
                            target = target.model_copy(update={"diff": diff})
                    if target.status != "ok":
                        status = "failed"
                        failure_stage = target.failure_stage or f"target_{target.status}"
                    scorer_context = ScorerContext(
                        definition=definition,
                        case=case,
                        project_dir=project_dir,
                        project_root=self.project_root,
                        target=target,
                        preflight=preflight,
                    )
                    for index, spec in enumerate(definition.scorers):
                        scorer_name = spec.profile
                        key = (
                            scorer_name
                            if scorer_name not in scores
                            else f"{scorer_name}#{index + 1}"
                        )
                        try:
                            scorer = get_scorer(scorer_name)
                            result = scorer(scorer_context, spec.config)
                        except EvalConfigError as exc:
                            result = ScorerResult(
                                name=scorer_name,
                                passed=False,
                                score=0.0,
                                failure_kind="scorer_config_error",
                                details={"error": str(exc)},
                            )
                        except Exception as exc:  # noqa: BLE001 - fail closed per scorer
                            result = ScorerResult(
                                name=scorer_name,
                                passed=False,
                                score=0.0,
                                failure_kind="scorer_error",
                                details={
                                    "error": str(exc),
                                    "error_type": type(exc).__name__,
                                },
                            )
                        # Preserve scorer profile index for prior-score consumers.
                        scores[key] = result
                        scorer_context.prior_scores[key] = result
                    if status != "completed":
                        failure_stage = failure_stage or target.failure_stage
                    elif not all(
                        item.passed or item.skipped for item in scores.values()
                    ):
                        failed = next(
                            (
                                item
                                for item in scores.values()
                                if not item.passed and not item.skipped
                            ),
                            None,
                        )
                        failure_stage = (
                            failed.failure_kind if failed is not None else "scoring_failed"
                        )
                        status = "failed"

        passed = (
            status == "completed"
            and (preflight is None or preflight.passed)
            and target.status == "ok"
            and all(item.passed or item.skipped for item in scores.values())
        )
        if not passed and status == "completed":
            status = "failed"
        if passed:
            failure_stage = None

        metrics: dict[str, Any] = {
            "usage": dict(target.usage),
            "score_count": len(scores),
            "scores_passed": sum(
                1 for item in scores.values() if item.passed and not item.skipped
            ),
            "scores_skipped": sum(1 for item in scores.values() if item.skipped),
        }
        attempt = AttemptResult(
            run_id=run_id,
            eval_id=definition.id,
            case_id=case.id,
            language=case.language,
            difficulty=case.difficulty,
            split=case.split,
            target_type=definition.target.type,
            target_ref=definition.target.ref,
            model=definition.overrides.model,
            prompt_label=definition.overrides.prompt_label,
            repeat_index=repeat_index,
            unscored=case.unscored,
            status=status,
            passed=passed,
            failure_stage=failure_stage,
            started_at=started,
            finished_at=_now(),
            duration_seconds=_elapsed(started),
            preflight=(
                {
                    "passed": preflight.passed,
                    "detail": preflight.detail,
                    "commands": [asdict(item) for item in preflight.commands],
                }
                if preflight is not None
                else None
            ),
            target=target,
            scores=scores,
            metrics=metrics,
        )
        return attempt

    def _select_cases(
        self,
        cases: list[EvalCase],
        *,
        case_ids: list[str] | None,
        split: str | None,
    ) -> list[EvalCase]:
        selected = cases
        if split is not None:
            if split not in {"train", "holdout"}:
                raise EvalConfigError(f"invalid split: {split!r}")
            selected = [case for case in selected if case.split == split]
        if case_ids:
            wanted = set(case_ids)
            selected = [case for case in selected if case.id in wanted]
            missing = wanted - {case.id for case in selected}
            if missing:
                raise EvalConfigError(
                    f"unknown eval case id(s): {', '.join(sorted(missing))}"
                )
        if not selected:
            raise EvalConfigError("no eval cases match the requested filters")
        return selected

    def _validated_cases(
        self, project_dir: Path
    ) -> list[EvalCase]:
        return validate_definition(
            self.definition,
            project_dir=project_dir,
            project_root=self.project_root,
            strict_config=self.strict_config,
            agents_dir=self.agents_dir,
            workflows_dir=self.workflows_dir,
        )

    async def dry_run(
        self,
        *,
        case_ids: list[str] | None = None,
        split: str | None = None,
    ) -> list[dict[str, Any]]:
        """Run validation and workspace preflight without invoking a target/model."""

        with self._project_context() as project_dir:
            cases = self._select_cases(
                self._validated_cases(project_dir),
                case_ids=case_ids,
                split=split,
            )
            results: list[dict[str, Any]] = []
            for case in cases:
                repo_path = resolve_case_workspace_repo(
                    self.definition,
                    case,
                    project_dir=project_dir,
                    project_root=self.project_root,
                )
                preflight = await asyncio.to_thread(
                    self._run_preflight,
                    self.definition,
                    case,
                    project_dir=project_dir,
                    repo_path=repo_path,
                )
                results.append(
                    {
                        "case_id": case.id,
                        "split": case.split,
                        "passed": preflight.passed,
                        "detail": preflight.detail,
                        "commands": [asdict(item) for item in preflight.commands],
                    }
                )
            return results

    async def run(
        self,
        *,
        case_ids: list[str] | None = None,
        split: str | None = None,
        repeats: int | None = None,
        output_dir: Path | None = None,
        on_attempt: Callable[[AttemptResult], None] | None = None,
    ) -> EvalRun:
        run_started = _now()
        run_id = _now().strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
        repeat_count = repeats or self.definition.repeats
        if repeat_count < 1:
            raise EvalConfigError("repeats must be >= 1")
        with self._project_context() as project_dir:
            cases = self._select_cases(
                self._validated_cases(project_dir),
                case_ids=case_ids,
                split=split,
            )
            attempts: list[AttemptResult] = []
            for case in cases:
                repo_path = resolve_case_workspace_repo(
                    self.definition,
                    case,
                    project_dir=project_dir,
                    project_root=self.project_root,
                )
                preflight = await asyncio.to_thread(
                    self._run_preflight,
                    self.definition,
                    case,
                    project_dir=project_dir,
                    repo_path=repo_path,
                )
                for repeat_index in range(repeat_count):
                    attempt = await self._run_attempt(
                        run_id=run_id,
                        definition=self.definition,
                        case=case,
                        project_dir=project_dir,
                        repo_path=repo_path,
                        preflight=preflight,
                        repeat_index=repeat_index,
                    )
                    attempts.append(attempt)
                    if on_attempt is not None:
                        on_attempt(attempt)
        finished = _now()
        run = EvalRun(
            run_id=run_id,
            eval_id=self.definition.id,
            definition_path=str(self.definition_path) if self.definition_path else None,
            dataset=self.definition.dataset,
            target_type=self.definition.target.type,
            target_ref=self.definition.target.ref,
            started_at=run_started,
            finished_at=finished,
            duration_seconds=_elapsed(run_started),
            attempts=attempts,
            summary=summarize_attempts(attempts),
            metadata={
                "repeats": repeat_count,
                "project_source": self.definition.project.source,
                "scorers": [spec.profile for spec in self.definition.scorers],
                "model": self.definition.overrides.model,
                "prompt_label": self.definition.overrides.prompt_label,
            },
        )
        if output_dir is not None:
            write_run_results(run, output_dir)
        return run


def _rate(passed: int, total: int) -> float:
    return (passed / total) if total else 0.0


def summarize_attempts(attempts: list[AttemptResult]) -> dict[str, Any]:
    scored = [item for item in attempts if not item.unscored]
    passed = sum(1 for item in scored if item.passed)
    failure_stages = Counter(
        item.failure_stage or "none"
        for item in scored
        if not item.passed
    )
    by_case: dict[str, dict[str, Any]] = {}
    by_split: dict[str, dict[str, Any]] = {}
    by_difficulty: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_scorer: dict[str, dict[str, Any]] = defaultdict(lambda: {"total": 0, "passed": 0})
    usage_totals: dict[str, float] = defaultdict(float)

    def add_bucket(bucket: dict[str, dict[str, Any]], key: str, item: AttemptResult) -> None:
        entry = bucket.setdefault(key, {"total": 0, "passed": 0})
        entry["total"] += 1
        entry["passed"] += int(item.passed)

    for item in attempts:
        if item.unscored:
            continue
        add_bucket(by_case, item.case_id, item)
        add_bucket(by_split, item.split, item)
        add_bucket(by_difficulty, item.difficulty, item)
        add_bucket(by_model, item.model or item.target_ref, item)
        for score_key, score in item.scores.items():
            if score.skipped:
                continue
            by_scorer[score_key]["total"] += 1
            by_scorer[score_key]["passed"] += int(score.passed)
        for usage_key, value in item.target.usage.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                usage_totals[usage_key] += float(value)

    def finalize(bucket: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        output: dict[str, dict[str, Any]] = {}
        for key in sorted(bucket):
            entry = bucket[key]
            output[key] = {
                **entry,
                "success_rate": _rate(entry["passed"], entry["total"]),
            }
        return output

    return {
        "total_attempts": len(attempts),
        "scored_attempts": len(scored),
        "unscored_attempts": len(attempts) - len(scored),
        "passed_attempts": passed,
        "failed_attempts": len(scored) - passed,
        "success_rate": _rate(passed, len(scored)),
        "by_case": finalize(by_case),
        "by_split": finalize(by_split),
        "by_difficulty": finalize(by_difficulty),
        "by_model": finalize(by_model),
        "by_scorer": {
            key: {
                **value,
                "success_rate": _rate(value["passed"], value["total"]),
            }
            for key, value in sorted(by_scorer.items())
        },
        "failure_stages": dict(sorted(failure_stages.items())),
        "usage_totals": dict(sorted(usage_totals.items())),
    }
