"""Persist eval results as JSONL/JSON and a human-readable markdown summary."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .models import EvalRun


def _pct(value: float) -> str:
    return f"{value:.0%}"


def summary_markdown(run: EvalRun) -> str:
    summary = run.summary
    lines = [
        f"# Eval run {run.run_id} — {run.eval_id}",
        "",
        f"- Target: `{run.target_type}:{run.target_ref}`",
        f"- Dataset: `{run.dataset}`",
        f"- Attempts: {summary.get('total_attempts', 0)} "
        f"(scored {summary.get('scored_attempts', 0)})",
        f"- Passed: {summary.get('passed_attempts', 0)}/{summary.get('scored_attempts', 0)} "
        f"({_pct(float(summary.get('success_rate', 0.0)))})",
        f"- Duration: {run.duration_seconds:.1f}s",
        "",
        "## By split",
        "",
        "| Split | Passed | Total | Success |",
        "|---|---:|---:|---:|",
    ]
    for key, item in (summary.get("by_split") or {}).items():
        lines.append(
            f"| {key} | {item['passed']} | {item['total']} | {_pct(item['success_rate'])} |"
        )
    if summary.get("by_difficulty"):
        lines.extend(
            [
                "",
                "## By difficulty",
                "",
                "| Difficulty | Passed | Total | Success |",
                "|---|---:|---:|---:|",
            ]
        )
        for key, item in summary["by_difficulty"].items():
            lines.append(
                f"| {key} | {item['passed']} | {item['total']} | "
                f"{_pct(item['success_rate'])} |"
            )
    if summary.get("by_case"):
        lines.extend(
            [
                "",
                "## By case",
                "",
                "| Case | Passed | Total | Success |",
                "|---|---:|---:|---:|",
            ]
        )
        for key, item in summary["by_case"].items():
            lines.append(
                f"| {key} | {item['passed']} | {item['total']} | "
                f"{_pct(item['success_rate'])} |"
            )
    if summary.get("by_scorer"):
        lines.extend(
            [
                "",
                "## By scorer",
                "",
                "| Scorer | Passed | Total | Success |",
                "|---|---:|---:|---:|",
            ]
        )
        for key, item in summary["by_scorer"].items():
            lines.append(
                f"| {key} | {item['passed']} | {item['total']} | "
                f"{_pct(item['success_rate'])} |"
            )
    if summary.get("failure_stages"):
        lines.extend(["", "## Failure stages", ""])
        for key, count in summary["failure_stages"].items():
            lines.append(f"- `{key}`: {count}")
    lines.extend(
        [
            "",
            "## Attempts",
            "",
            "| Case | Repeat | Passed | Failure stage | Duration (s) |",
            "|---|---:|---|---|---:|",
        ]
    )
    for attempt in run.attempts:
        lines.append(
            f"| {attempt.case_id} | {attempt.repeat_index} | "
            f"{'yes' if attempt.passed else 'no'} | "
            f"{attempt.failure_stage or ''} | {attempt.duration_seconds:.2f} |"
        )
    lines.append("")
    return "\n".join(lines)


def write_run_results(run: EvalRun, output_dir: Path) -> dict[str, Path]:
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    attempts_path = destination / "attempts.jsonl"
    with attempts_path.open("w", encoding="utf-8") as handle:
        for attempt in run.attempts:
            handle.write(attempt.model_dump_json() + "\n")
    run_path = destination / "run.json"
    run_path.write_text(run.model_dump_json(indent=2) + "\n", encoding="utf-8")
    summary_path = destination / "summary.md"
    summary_path.write_text(summary_markdown(run), encoding="utf-8")
    return {
        "attempts": attempts_path,
        "run": run_path,
        "summary": summary_path,
    }


def _truncate(text: Any, limit: int = 400) -> str:
    value = str(text)
    if len(value) <= limit:
        return value
    return f"{value[:limit]}… [truncated; see attempts.jsonl]"


def _score_detail(score: Any) -> str:
    details = score.details or {}
    if details.get("error"):
        return _truncate(details["error"], 500)
    if details.get("failed_checks"):
        return "failed checks: " + ", ".join(str(item) for item in details["failed_checks"])
    if details.get("missing"):
        return "missing: " + ", ".join(str(item) for item in details["missing"])
    if details.get("disallowed_files"):
        return "disallowed files: " + ", ".join(
            str(item) for item in details["disallowed_files"]
        )
    if details.get("commands"):
        for command in details["commands"]:
            if not command.get("passed"):
                output = command.get("output") or command.get("error") or ""
                return (
                    f"command failed: {command.get('command')!r} "
                    f"(exit={command.get('exit_code')}): {_truncate(output, 300)}"
                )
    return _truncate(details, 300)


def attempt_console_lines(attempt: Any) -> list[str]:
    status = "PASS" if attempt.passed else "FAIL"
    suffix = f" ({attempt.failure_stage})" if attempt.failure_stage else ""
    lines = [f"  attempt {attempt.case_id}#{attempt.repeat_index}: {status}{suffix}"]
    if attempt.passed:
        return lines
    if attempt.preflight and not attempt.preflight.get("passed"):
        lines.append(f"    preflight: {attempt.preflight.get('detail')}")
    if attempt.target.error:
        lines.append(
            f"    target {attempt.target.status}: {_truncate(attempt.target.error, 500)}"
        )
    for key, score in attempt.scores.items():
        if score.passed or score.skipped:
            continue
        lines.append(
            f"    scorer {key}: {score.failure_kind or 'failed'} — {_score_detail(score)}"
        )
    output = (attempt.target.output or "").strip()
    if output:
        lines.append(f"    output preview: {_truncate(repr(output), 600)}")
    return lines


def print_summary(run: EvalRun) -> None:
    summary = run.summary
    print(
        f"eval={run.eval_id} target={run.target_type}:{run.target_ref} "
        f"passed={summary.get('passed_attempts', 0)}/{summary.get('scored_attempts', 0)} "
        f"({_pct(float(summary.get('success_rate', 0.0)))})"
    )
    for scope in ("by_split", "by_difficulty", "by_scorer"):
        bucket: dict[str, Any] = summary.get(scope) or {}
        if not bucket:
            continue
        parts = [
            f"{key}={item['passed']}/{item['total']} ({_pct(item['success_rate'])})"
            for key, item in bucket.items()
        ]
        print(f"{scope[3:]}: " + ", ".join(parts))
    stages = summary.get("failure_stages") or {}
    if stages:
        print("failure_stages: " + ", ".join(f"{key}={value}" for key, value in stages.items()))
