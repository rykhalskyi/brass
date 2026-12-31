"""Brass bug-fix/agent eval runner CLI (Phase 6 E0/E1 foundation).

Examples:
    uv run python scripts/bugfix_eval.py validate \\
        tests/eval/definitions/planner_local_pilot.yaml \\
        --agents-dir tests/eval/agents
    uv run python scripts/bugfix_eval.py run \\
        tests/eval/definitions/planner_local_pilot.yaml \\
        --agents-dir tests/eval/agents --prompts-dir tests/eval/prompts \\
        --repeat 3 --out eval-results/planner-pilot
    uv run python scripts/bugfix_eval.py run \\
        tests/eval/definitions/bug_fix_local_pilot.yaml \\
        --agents-dir tests/eval/agents --prompts-dir tests/eval/prompts \\
        --workflows-dir tests/eval/workflows --allow-local-sandbox
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.evals import (
    EvalConfigError,
    EvalRunner,
    EvalTargetError,
    TargetRequest,
    TargetResult,
    build_target_executor,
    load_definition,
    prepare_project,
    validate_definition,
)
from app.evals.results import print_summary
from app.registries.mcp_registry import McpRegistry
from app.registries.skill_registry import SkillRegistry
from app.services.sandbox import SandboxConfig, SandboxManager


class _UnusedExecutor:
    async def execute(self, request: TargetRequest) -> TargetResult:
        raise EvalTargetError("dry-run must not execute targets")


def _definition_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("definition", type=Path, help="eval definition YAML path")
    parser.add_argument("--agents-dir", default=None, help="agent config directory")
    parser.add_argument("--workflows-dir", default=None, help="workflow config directory")


def _registry_dirs(
    definition: Any, args: argparse.Namespace
) -> tuple[Path | None, Path | None]:
    settings = get_settings()
    agents_dir: Path | None = None
    workflows_dir: Path | None = None
    if definition.target.type == "agent":
        agents_dir = (
            Path(args.agents_dir) if args.agents_dir else settings.agents_dir
        )
        if args.workflows_dir:
            workflows_dir = Path(args.workflows_dir)
    else:
        workflows_dir = (
            Path(args.workflows_dir) if args.workflows_dir else settings.workflows_dir
        )
        agents_dir = Path(args.agents_dir) if args.agents_dir else settings.agents_dir
    return agents_dir, workflows_dir


def _validate(definition_path: Path, args: argparse.Namespace) -> int:
    definition = load_definition(definition_path)
    project_root = Path.cwd().resolve()
    agents_dir, workflows_dir = _registry_dirs(definition, args)
    with tempfile.TemporaryDirectory(prefix="brass-eval-validate-") as tmp:
        project_dir = prepare_project(
            definition, project_root=project_root, work_dir=Path(tmp)
        )
        cases = validate_definition(
            definition,
            project_dir=project_dir,
            project_root=project_root,
            strict_config=True,
            agents_dir=agents_dir,
            workflows_dir=workflows_dir,
        )
    print(
        f"valid eval definition {definition.id!r}: {len(cases)} case(s), "
        f"target={definition.target.type}:{definition.target.ref}, "
        f"scorers={', '.join(spec.profile for spec in definition.scorers)}"
    )
    for case in cases:
        print(f"  - {case.id} [{case.split}/{case.difficulty}/{case.language or 'n/a'}]")
    return 0


def _list_cases(definition_path: Path, args: argparse.Namespace) -> int:
    definition = load_definition(definition_path)
    project_root = Path.cwd().resolve()
    agents_dir, workflows_dir = _registry_dirs(definition, args)
    with tempfile.TemporaryDirectory(prefix="brass-eval-list-") as tmp:
        project_dir = prepare_project(
            definition, project_root=project_root, work_dir=Path(tmp)
        )
        cases = validate_definition(
            definition,
            project_dir=project_dir,
            project_root=project_root,
            strict_config=True,
            agents_dir=agents_dir,
            workflows_dir=workflows_dir,
        )
    for case in cases:
        print(
            f"{case.id}\t{case.split}\t{case.difficulty}\t"
            f"{case.language or '-'}\tunscored={case.unscored}"
        )
    return 0


def _sandbox_manager(args: argparse.Namespace) -> SandboxManager:
    settings = get_settings()
    base = SandboxConfig.load(settings.sandbox_config_file)
    allow_local = bool(settings.sandbox_allow_local_backend)
    if args.allow_local_sandbox:
        allow_local = True
    config = base.with_overrides(
        backend=settings.sandbox_backend,
        allow_local_backend=allow_local,
        namespace=settings.sandbox_namespace,
        image=settings.sandbox_image,
        runner_port=settings.sandbox_runner_port,
        startup_timeout_seconds=settings.sandbox_startup_timeout_seconds,
    )
    return SandboxManager(config)


async def _run(args: argparse.Namespace) -> int:
    definition = load_definition(args.definition)
    if args.model:
        definition.overrides.model = args.model
    if args.prompt_label:
        definition.overrides.prompt_label = args.prompt_label
    settings = get_settings()
    agents_dir, workflows_dir = _registry_dirs(definition, args)
    assert agents_dir is not None
    if definition.target.type == "workflow" and workflows_dir is None:
        raise EvalConfigError("workflow target requires --workflows-dir")
    prompts_dir = Path(args.prompts_dir) if args.prompts_dir else settings.prompts_dir
    scripts_dir = Path(args.scripts_dir) if args.scripts_dir else settings.scripts_dir
    if args.dry_run:
        executor: Any = _UnusedExecutor()
    else:
        mcp_registry = McpRegistry.load(settings.registries_dir / "mcp.yaml")
        skill_registry = SkillRegistry.load(
            settings.registries_dir / "skills.yaml", settings.config_dir
        )
        sandbox_manager = (
            _sandbox_manager(args) if definition.target.type == "workflow" else None
        )
        executor = build_target_executor(
            target_type=definition.target.type,
            agents_dir=agents_dir,
            prompts_dir=prompts_dir,
            workflows_dir=workflows_dir,
            scripts_dir=scripts_dir,
            mcp_registry=mcp_registry,
            skill_registry=skill_registry,
            sandbox_manager=sandbox_manager,
        )
    try:
        runner = EvalRunner(
            definition,
            executor=executor,
            project_root=Path.cwd().resolve(),
            definition_path=args.definition.resolve(),
            agents_dir=agents_dir,
            workflows_dir=workflows_dir,
        )
        if args.dry_run:
            results = await runner.dry_run(case_ids=args.case or None, split=args.split)
            for result in results:
                status = "PASS" if result["passed"] else "FAIL"
                print(
                    f"  dry-run {result['case_id']} [{result['split']}]: "
                    f"{status} — {result['detail']}"
                )
            return 0 if all(result["passed"] for result in results) else 1
        if args.out is not None:
            output_dir = Path(args.out)
            if output_dir.exists() and any(output_dir.iterdir()) and not args.force:
                raise EvalConfigError(
                    f"output directory {output_dir} already exists and is not empty; "
                    "choose a new --out path or pass --force"
                )
        else:
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            output_dir = (
                Path("eval-results")
                / f"{definition.id}-{stamp}-{uuid.uuid4().hex[:6]}"
            )
        run = await runner.run(
            case_ids=args.case or None,
            split=args.split,
            repeats=args.repeat,
            output_dir=output_dir,
            on_attempt=lambda attempt: print(
                f"  attempt {attempt.case_id}#{attempt.repeat_index}: "
                f"{'PASS' if attempt.passed else 'FAIL'}"
                + (f" ({attempt.failure_stage})" if attempt.failure_stage else "")
            ),
        )
    finally:
        close = getattr(executor, "aclose", None)
        if callable(close):
            await close()
    print_summary(run)
    print(f"results written to {output_dir}")
    return (
        0
        if all(attempt.passed for attempt in run.attempts if not attempt.unscored)
        else 1
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    validate_parser = sub.add_parser("validate", help="validate an eval definition")
    _definition_args(validate_parser)
    list_parser = sub.add_parser("list", help="list cases in an eval definition")
    _definition_args(list_parser)
    run_parser = sub.add_parser("run", help="run an eval definition")
    _definition_args(run_parser)
    run_parser.add_argument("--case", action="append", help="only run this case id")
    run_parser.add_argument("--split", choices=["train", "holdout"], default=None)
    run_parser.add_argument(
        "--repeat", type=int, default=None, help="override repeat count N"
    )
    run_parser.add_argument(
        "--out", type=Path, default=None, help="output results directory"
    )
    run_parser.add_argument(
        "--force", action="store_true", help="allow writing into non-empty --out"
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate + preflight only; no model calls",
    )
    run_parser.add_argument("--model", default=None, help="override target model")
    run_parser.add_argument("--prompt-label", default=None, help="override prompt label")
    run_parser.add_argument("--prompts-dir", default=None, help="prompt config directory")
    run_parser.add_argument("--scripts-dir", default=None, help="script config directory")
    run_parser.add_argument(
        "--allow-local-sandbox",
        action="store_true",
        help="allow local sandbox backend for workflow evals",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            return _validate(args.definition, args)
        if args.command == "list":
            return _list_cases(args.definition, args)
        if args.command == "run":
            return asyncio.run(_run(args))
        parser.error(f"unknown command: {args.command}")
    except EvalConfigError as exc:
        print(f"eval config error: {exc}", file=sys.stderr)
        return 2
    except EvalTargetError as exc:
        print(f"eval target error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
