"""Deterministic workspace helpers for eval preparation and scoring."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from .config import resolve_asset_path
from .models import HiddenTestFile, PreflightCommandResult

_MAX_OUTPUT_CHARS = 8000


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "brass-eval")
    env.setdefault("GIT_AUTHOR_EMAIL", "brass-eval@localhost")
    env.setdefault("GIT_COMMITTER_NAME", "brass-eval")
    env.setdefault("GIT_COMMITTER_EMAIL", "brass-eval@localhost")
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def copy_fixture_repo(source: Path, destination: Path) -> Path:
    if not source.is_dir():
        raise ValueError(f"fixture repo is not a directory: {source}")
    if destination.exists():
        shutil.rmtree(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        source,
        destination,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
    )
    return destination


def checkout_commit(workspace: Path, commit: str) -> None:
    if not (workspace / ".git").exists():
        raise ValueError(f"cannot checkout commit {commit!r}: fixture has no .git")
    result = subprocess.run(
        ["git", "checkout", "--quiet", "--detach", commit],
        cwd=workspace,
        check=False,
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    if result.returncode != 0:
        raise ValueError(
            f"cannot checkout fixture commit {commit!r}: "
            f"{(result.stderr or result.stdout).strip()}"
        )


def ensure_git_baseline(workspace: Path) -> None:
    if not (workspace / ".git").exists():
        subprocess.run(
            ["git", "init", "--quiet"],
            cwd=workspace,
            check=True,
            capture_output=True,
            text=True,
            env=_git_env(),
        )
    subprocess.run(
        ["git", "add", "-A"],
        cwd=workspace,
        check=True,
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    staged = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=workspace,
        check=False,
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    if staged.returncode == 0:
        return
    subprocess.run(
        ["git", "commit", "--quiet", "-m", "eval baseline"],
        cwd=workspace,
        check=True,
        capture_output=True,
        text=True,
        env=_git_env(),
    )


def workspace_diff(workspace: Path) -> str:
    if not (workspace / ".git").exists():
        return ""
    subprocess.run(
        ["git", "add", "-N", "."],
        cwd=workspace,
        check=False,
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    result = subprocess.run(
        ["git", "diff", "--no-color", "--no-ext-diff"],
        cwd=workspace,
        check=False,
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    return result.stdout


def apply_diff(workspace: Path, diff: str) -> tuple[bool, str]:
    if not diff.strip():
        return False, "diff is empty"
    if not (workspace / ".git").exists():
        ensure_git_baseline(workspace)
    result = subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        cwd=workspace,
        input=diff,
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    return result.returncode == 0, (result.stderr or result.stdout).strip()


def overlay_hidden_tests(
    hidden_tests: list[HiddenTestFile],
    *,
    project_dir: Path,
    project_root: Path,
    workspace: Path,
) -> list[dict[str, str]]:
    copied: list[dict[str, str]] = []
    workspace_resolved = workspace.resolve()
    for item in hidden_tests:
        source = resolve_asset_path(
            item.src, project_dir=project_dir, project_root=project_root
        )
        dest_relative = item.dest or item.src
        raw_dest = Path(dest_relative)
        if raw_dest.is_absolute():
            raise ValueError(f"hidden test destination must be relative: {dest_relative!r}")
        destination = (workspace_resolved / raw_dest).resolve()
        try:
            destination.relative_to(workspace_resolved)
        except ValueError as exc:
            raise ValueError(
                f"hidden test destination escapes workspace: {dest_relative!r}"
            ) from exc
        if destination.exists():
            if destination.is_dir():
                shutil.rmtree(destination)
            else:
                destination.unlink()
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(
                source,
                destination,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
            )
        else:
            shutil.copy2(source, destination)
        copied.append({"src": item.src, "dest": dest_relative})
    return copied


def run_commands(
    workspace: Path,
    commands: list[str],
    *,
    timeout_seconds: int = 120,
) -> list[PreflightCommandResult]:
    env = os.environ.copy()
    python_bin = str(Path(sys.executable).parent)
    current_path = env.get("PATH", "")
    env["PATH"] = f"{python_bin}:{current_path}" if current_path else python_bin
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    results: list[PreflightCommandResult] = []
    for command in commands:
        try:
            proc = subprocess.run(
                command,
                cwd=workspace,
                shell=True,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                env=env,
            )
            output = (proc.stdout or "") + (proc.stderr or "")
            if len(output) > _MAX_OUTPUT_CHARS:
                output = output[:_MAX_OUTPUT_CHARS] + "\n...[truncated]"
            results.append(
                PreflightCommandResult(
                    command=command,
                    exit_code=proc.returncode,
                    passed=proc.returncode == 0,
                    output=output.strip(),
                )
            )
        except subprocess.TimeoutExpired as exc:
            output = ""
            if exc.stdout:
                output += exc.stdout if isinstance(exc.stdout, str) else exc.stdout.decode(
                    "utf-8", errors="replace"
                )
            if exc.stderr:
                output += exc.stderr if isinstance(exc.stderr, str) else exc.stderr.decode(
                    "utf-8", errors="replace"
                )
            output = output.strip()[:_MAX_OUTPUT_CHARS]
            results.append(
                PreflightCommandResult(
                    command=command,
                    exit_code=None,
                    passed=False,
                    output=output,
                    error=f"timeout after {timeout_seconds}s",
                )
            )
        except OSError as exc:
            results.append(
                PreflightCommandResult(
                    command=command,
                    exit_code=None,
                    passed=False,
                    error=str(exc),
                )
            )
    return results
