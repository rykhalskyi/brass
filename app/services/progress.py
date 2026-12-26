"""Safe, concise user-facing progress messages for streaming runs."""

from __future__ import annotations

import re
from typing import Any

from .audit import sanitize_text
from .redaction import redact_text

_PATCH_TARGET_RE = re.compile(r"^\+\+\+\s+(?:b/)?(.+?)\s*$", re.MULTILINE)


def _argument_dict(arguments: Any) -> dict[str, Any]:
    return arguments if isinstance(arguments, dict) else {}


def _short_path(value: Any, *, default: str = "file") -> str:
    text = redact_text(value, 160)
    return text or default


def _patch_target(patch: Any) -> tuple[str, int]:
    if not isinstance(patch, str):
        return "file", 0
    match = _PATCH_TARGET_RE.search(patch)
    target = match.group(1) if match else "file"
    if target.startswith("repo/"):
        target = f"/workspace/{target}"
    changed = 0
    for line in patch.splitlines():
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith(("+", "-")):
            changed += 1
    return _short_path(target), changed


def describe_tool_call(tool_name: str, arguments: Any) -> str:
    """Describe a tool invocation without exposing raw/secrets-heavy arguments."""
    name = sanitize_text(tool_name, 128)
    args = _argument_dict(arguments)
    short = name.rsplit("__", 1)[-1]
    if short == "read_file":
        path = _short_path(args.get("path"))
        offset = args.get("offset")
        limit = args.get("limit")
        if isinstance(offset, int) and isinstance(limit, int):
            end = offset + max(0, limit - 1)
            return f"reading `{path}` (lines {offset}-{end})"
        return f"reading `{path}`"
    if short == "apply_patch":
        target, changed = _patch_target(args.get("patch"))
        suffix = f" ({changed} changed lines)" if changed else ""
        return f"applying patch to `{target}`{suffix}"
    if short == "write_file":
        return f"writing `{_short_path(args.get('path'))}`"
    if short == "edit_file":
        return f"editing `{_short_path(args.get('path'))}`"
    if short == "list_dir":
        return f"listing `{_short_path(args.get('path'), default='/workspace')}`"
    if short == "grep":
        pattern = redact_text(args.get("pattern", ""), 60)
        path = _short_path(args.get("path"), default="/workspace/repo")
        return f"searching `{pattern}` in `{path}`"
    if short == "exec":
        command = redact_text(args.get("command", ""), 120)
        return f"running `{command}`" if command else "running a command"
    if short == "load_skill":
        skill = redact_text(args.get("id", ""), 60)
        return f"loading skill `{skill}`" if skill else "loading a skill"
    return f"calling `{name}`"


def describe_tool_result(
    tool_name: str,
    *,
    ok: bool,
    detail: str | None = None,
) -> str:
    name = sanitize_text(tool_name, 128)
    if ok:
        return f"`{name}` done"
    reason = redact_text(detail or "failed", 140)
    return f"`{name}` failed: {reason}"


def tool_error_detail(error_text: Any) -> str:
    text = str(error_text or "")
    text = re.sub(r"^ERROR:\s*", "", text.strip(), flags=re.IGNORECASE)
    first_line = text.splitlines()[0] if text.splitlines() else ""
    return redact_text(first_line or "tool error", 140)


def _marker_line(output: str, marker: str) -> str | None:
    pattern = re.compile(rf"^\s*{re.escape(marker)}\s*(.*)$", re.MULTILINE)
    match = pattern.search(output)
    if match is None:
        return None
    return match.group(1).strip()


def summarize_agent_output(output: Any, status: str = "ok") -> str:
    """Extract a compact, useful summary from an agent's final text."""
    text = str(output or "")
    blocked = _marker_line(text, "BLOCKED:")
    if blocked is not None:
        return redact_text(f"blocked: {blocked or 'stopped'}", 180)
    if "PLAN_READY" in text:
        summary = _marker_line(text, "SUMMARY:") or "plan ready"
        steps = len(re.findall(r"^\s*STEP\s+\d+\b", text, re.MULTILINE))
        files = re.findall(r"^\s*FILE:\s*(.+?)\s*$", text, re.MULTILINE)
        unique_files = list(dict.fromkeys(files))
        parts = [f"plan ready: {summary}"]
        details: list[str] = []
        if steps:
            details.append(f"{steps} step{'s' if steps != 1 else ''}")
        if unique_files:
            details.append(", ".join(unique_files[:3]))
        if details:
            parts.append(f" ({'; '.join(details)})")
        return redact_text("".join(parts), 200)
    branch = _marker_line(text, "BRANCH_NAME:")
    if branch:
        return redact_text(f"branch ready: {branch}", 180)
    if "CHANGES_READY" in text:
        summary = _marker_line(text, "SUMMARY:") or "changes ready"
        return redact_text(f"finished: {summary}", 180)
    review_status = _marker_line(text, "REVIEW_STATUS:")
    if review_status:
        return redact_text(f"review status: {review_status}", 180)
    pr_url = _marker_line(text, "PR_URL:")
    if pr_url:
        return redact_text(f"pull request ready: {pr_url}", 180)
    if status and status != "ok":
        line = next((part.strip() for part in text.splitlines() if part.strip()), "")
        return redact_text(line or status, 180)
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    return redact_text(line or "ok", 180)
