"""Command-line entrypoint for building capsule artifacts inside a sandbox."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .artifacts import default_artifact_path
from .builder import BuildRequest, CapsuleBuildError, build_and_write, ref_json
from .version import BUILDER_NAME, BUILDER_VERSION


def _parse_include(value: str, parser: argparse.ArgumentParser) -> dict:
    result = {
        "include_source": True,
        "include_scope": True,
        "dependency_depth": 1,
        "caller_depth": 1,
        "include_tests": True,
        "include_contracts": True,
    }
    if not value:
        return result
    for part in value.split(","):
        token = part.strip().lower()
        if not token:
            continue
        if token == "source":
            result["include_source"] = True
        elif token in ("no-source", "source=0", "source=false"):
            result["include_source"] = False
        elif token == "scope":
            result["include_scope"] = True
        elif token in ("no-scope", "scope=0", "scope=false"):
            result["include_scope"] = False
        elif token.startswith(("deps=", "dependencies=", "dependency=")):
            raw = token.split("=", 1)[1]
            try:
                result["dependency_depth"] = int(raw)
            except ValueError as exc:
                raise ValueError(f"invalid dependency depth: {raw!r}") from exc
        elif token in ("deps", "dependencies"):
            result["dependency_depth"] = 1
        elif token.startswith(("callers=", "caller=")):
            raw = token.split("=", 1)[1]
            try:
                result["caller_depth"] = int(raw)
            except ValueError as exc:
                raise ValueError(f"invalid caller depth: {raw!r}") from exc
        elif token == "callers":
            result["caller_depth"] = 1
        elif token == "tests":
            result["include_tests"] = True
        elif token in ("no-tests", "tests=0", "tests=false"):
            result["include_tests"] = False
        elif token == "contracts":
            result["include_contracts"] = True
        elif token in ("no-contracts", "contracts=0", "contracts=false"):
            result["include_contracts"] = False
        else:
            parser.error(f"unknown --include item: {part!r}")
    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=BUILDER_NAME)
    parser.add_argument("--version", action="version", version=f"{BUILDER_NAME} {BUILDER_VERSION}")
    sub = parser.add_subparsers(dest="command")
    build = sub.add_parser("build", help="build a deterministic context capsule")
    build.add_argument("--version", action="version", version=BUILDER_VERSION)
    build.add_argument(
        "--repo",
        default=None,
        help="repository checkout path (default: $SANDBOX_WORKDIR/repo)",
    )
    build.add_argument("--out", default=None, help="artifact output path")
    build.add_argument("--task-kind", default="investigate_bug")
    build.add_argument("--question", default="")
    build.add_argument("--problem", default="")
    build.add_argument("--problem-source", default="user_request")
    build.add_argument("--hints", default="")
    build.add_argument("--output-contract", default="root_cause_v1")
    build.add_argument(
        "--target",
        default="auto",
        help="auto|symbol|file|stack_trace or an explicit target",
    )
    build.add_argument("--target-value", default=None)
    build.add_argument("--adapters", default="auto", help="auto or comma-separated adapter names")
    build.add_argument(
        "--include",
        default="source,scope,deps=1,callers=1,tests,contracts",
        help="comma-separated include flags, e.g. source,scope,deps=1,callers=1,tests,contracts",
    )
    build.add_argument("--max-tokens", type=int, default=1200)
    build.add_argument("--reserve-output-tokens", type=int, default=0)
    build.add_argument("--constraint", action="append", default=[])
    build.add_argument("--workflow-id", default=None)
    build.add_argument("--node-id", default=None)
    build.add_argument("--config-version", default=None)
    build.add_argument("--repo-commit", default=None)
    build.add_argument("--print-capsule", action="store_true", help="print full capsule JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command not in (None, "build"):
        parser.error(f"unknown command: {args.command}")
    if args.command is None:
        parser.print_help()
        return 0
    target = (args.target or "auto").strip()
    target_mode = target if target in ("auto", "symbol", "file", "stack_trace") else "auto"
    explicit_target = args.target_value
    if target not in ("auto", "symbol", "file", "stack_trace"):
        explicit_target = target
    elif args.target_value:
        explicit_target = args.target_value
    try:
        include = _parse_include(args.include, parser)
        workspace = os.environ.get("SANDBOX_WORKDIR", "/workspace").rstrip("/") or "/workspace"
        repo_path = Path(args.repo or f"{workspace}/repo")
        request = BuildRequest(
            repo_root=repo_path,
            task_kind=args.task_kind,
            question=args.question,
            problem_text=args.problem,
            problem_source=args.problem_source,
            hints=args.hints,
            output_contract=args.output_contract,
            target_mode=target_mode,
            explicit_target=explicit_target,
            adapters=args.adapters,
            max_tokens=args.max_tokens,
            reserve_output_tokens=args.reserve_output_tokens,
            constraints=list(args.constraint or []),
            workflow_id=args.workflow_id,
            node_id=args.node_id,
            config_version=args.config_version,
            repo_commit=args.repo_commit,
            **include,
        )
        out_path = args.out or default_artifact_path(args.node_id)
        capsule, ref = build_and_write(request, out_path)
    except (CapsuleBuildError, ValueError, OSError) as exc:
        print(f"{BUILDER_NAME}: error: {exc}", file=sys.stderr)
        return 2
    if args.print_capsule:
        print(json.dumps(capsule.to_dict(), sort_keys=True, indent=2))
    else:
        print(ref_json(ref))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
